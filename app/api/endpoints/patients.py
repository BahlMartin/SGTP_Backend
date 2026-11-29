"""
Controlador de Endpoints para Gestión de Pacientes.
"""
from django.urls import path, include
from rest_framework import viewsets, status
from rest_framework.decorators import action
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.routers import DefaultRouter
from rest_framework.permissions import IsAuthenticated

from app.models.patient import Paciente
from app.models.user import RolPersonal
from app.models.audit import AccionAuditoria, ResultadoAuditoria
from app.schemas.patient import PacienteSerializer
from app.schemas.ticket import TicketHistorialDetailSerializer
from app.core.permissions import RolePorAccion
from app.services.audit_service import AuditService, enmascarar_dni
from app.services.patient_service import PatientService


class PacienteViewSet(viewsets.ModelViewSet):
    """
    CRUD de Pacientes.
    Implementa borrado lógico (Soft-Delete) y búsqueda rápida por DNI y N° de Afiliado.
    """
    queryset = Paciente.objects.all().order_by('dni')
    serializer_class = PacienteSerializer
    permission_classes = [IsAuthenticated, RolePorAccion]
    roles_por_accion = {
        'buscar': {RolPersonal.ADMISION, RolPersonal.BOX, RolPersonal.JEFA, RolPersonal.ADMIN},
        'buscar_por_dni': {RolPersonal.ADMISION, RolPersonal.BOX, RolPersonal.JEFA, RolPersonal.ADMIN},
        'historial': {RolPersonal.ADMISION, RolPersonal.BOX, RolPersonal.JEFA, RolPersonal.ADMIN},
        'retrieve': {RolPersonal.ADMISION, RolPersonal.BOX, RolPersonal.JEFA, RolPersonal.ADMIN},
        'create': {RolPersonal.ADMISION, RolPersonal.JEFA, RolPersonal.ADMIN},
        'update': {RolPersonal.ADMISION, RolPersonal.JEFA, RolPersonal.ADMIN},
        'partial_update': {RolPersonal.ADMISION, RolPersonal.JEFA, RolPersonal.ADMIN},
        'list': {RolPersonal.JEFA, RolPersonal.ADMIN},
        'destroy': {RolPersonal.JEFA, RolPersonal.ADMIN},
    }

    @property
    def throttle_scope(self):
        if getattr(self, 'action', None) in ('buscar', 'buscar_por_dni', 'list'):
            return 'busqueda'
        return None

    def list(self, request: Request, *args, **kwargs) -> Response:
        search = request.query_params.get('search')
        if search is not None and search.strip():
            scope = request.query_params.get('scope', 'all')
            exact_raw = str(request.query_params.get('exact', 'false')).strip().lower()
            exact = exact_raw in ('true', '1', 'yes', 'si')
            limit = request.query_params.get('limit', 20)
            pacientes = PatientService.buscar_pacientes(
                query=search,
                scope=scope,
                exact=exact,
                limit=limit,
            )
            page = self.paginate_queryset(pacientes)
            if page is not None:
                serializer = self.get_serializer(page, many=True)
                return self.get_paginated_response(serializer.data)
            serializer = self.get_serializer(pacientes, many=True)
            return Response(serializer.data, status=status.HTTP_200_OK)
        return super().list(request, *args, **kwargs)

    def perform_create(self, serializer):
        paciente = serializer.save()
        enmascarado = enmascarar_dni(paciente.dni)
        AuditService.registrar_evento(
            accion=AccionAuditoria.PACIENTE_CREADO,
            usuario=self.request.user,
            resultado=ResultadoAuditoria.EXITO,
            descripcion=f'Alta de paciente #{paciente.pk} (DNI: {enmascarado})',
            entidad_tipo='Paciente',
            entidad_id=paciente.pk,
            metadata={'paciente_id': paciente.pk, 'dni_enmascarado': enmascarado},
            request=self.request
        )

    def perform_update(self, serializer):
        paciente = serializer.save()
        enmascarado = enmascarar_dni(paciente.dni)
        AuditService.registrar_evento(
            accion=AccionAuditoria.PACIENTE_EDITADO,
            usuario=self.request.user,
            resultado=ResultadoAuditoria.EXITO,
            descripcion=f'Actualización de paciente #{paciente.pk} (DNI: {enmascarado})',
            entidad_tipo='Paciente',
            entidad_id=paciente.pk,
            metadata={'paciente_id': paciente.pk, 'dni_enmascarado': enmascarado},
            request=self.request
        )

    def perform_destroy(self, instance: Paciente) -> None:
        """Aplica borrado lógico en lugar de borrado físico destructivo."""
        instance.delete()

    @action(
        detail=False,
        methods=['get'],
        url_path='buscar',
    )
    def buscar(self, request: Request) -> Response:
        """
        Búsqueda unificada GET de pacientes por DNI y/o N° de afiliado.
        Siempre retorna HTTP 200 con { results, count } (nunca 404).
        """
        q = request.query_params.get('q', '')
        scope = request.query_params.get('scope', 'all')
        exact_raw = str(request.query_params.get('exact', 'false')).strip().lower()
        exact = exact_raw in ('true', '1', 'yes', 'si')
        limit = request.query_params.get('limit', 20)

        pacientes = PatientService.buscar_pacientes(
            query=q,
            scope=scope,
            exact=exact,
            limit=limit,
        )
        serializer = PacienteSerializer(pacientes, many=True)
        return Response(
            {
                'results': serializer.data,
                'count': len(serializer.data),
            },
            status=status.HTTP_200_OK,
        )

    @action(
        detail=False,
        methods=['post'],
        url_path='buscar-por-dni',
    )
    def buscar_por_dni(self, request: Request) -> Response:
        """Endpoint asistencial directo para verificación de antecedentes en Admisión vía POST."""
        dni = request.data.get('dni')
        if not dni:
            return Response(
                {"detail": "El campo 'dni' es requerido en el cuerpo de la solicitud."},
                status=status.HTTP_400_BAD_REQUEST
            )

        try:
            paciente = Paciente.objects.get(dni=int(dni))
            serializer = self.get_serializer(paciente)
            return Response(serializer.data, status=status.HTTP_200_OK)
        except (ValueError, TypeError):
            return Response(
                {"detail": "El DNI proporcionado debe ser numérico."},
                status=status.HTTP_400_BAD_REQUEST
            )
        except Paciente.DoesNotExist:
            return Response(
                {"detail": f"No se encontró ningún paciente registrado con DNI {dni}."},
                status=status.HTTP_404_NOT_FOUND
            )

    @action(detail=True, methods=['get'], url_path='historial')
    def historial(self, request: Request, pk=None) -> Response:
        """
        Retorna el historial asistencial consolidado del paciente.
        Incluye sus atenciones previas (tickets) con datos completos de admisión,
        estudios y profesional/box de atención (AsignacionesBox).
        """
        paciente = self.get_object()
        tickets_qs = (
            paciente.tickets.filter(is_deleted=False)
            .select_related('personal_admision', 'box_actual')
            .prefetch_related(
                'estudios__estudio',
                'asignaciones_historial__personal',
                'asignaciones_historial__box'
            )
            .order_by('-fecha_hora_admision')
        )
        tickets = list(tickets_qs[:200])

        AuditService.registrar_evento(
            accion=AccionAuditoria.HISTORIAL_PACIENTE_CONSULTADO,
            usuario=request.user,
            resultado=ResultadoAuditoria.EXITO,
            descripcion=f'Consulta de historial asistencial de paciente #{paciente.pk}',
            entidad_tipo='Paciente',
            entidad_id=paciente.pk,
            metadata={'paciente_id': paciente.pk, 'total_atenciones': len(tickets)},
            request=request
        )

        return Response({
            'paciente': PacienteSerializer(paciente).data,
            'atenciones': TicketHistorialDetailSerializer(tickets, many=True).data
        }, status=status.HTTP_200_OK)


app_name = 'patients_endpoints'

router = DefaultRouter()
router.register(r'', PacienteViewSet, basename='patients')

urlpatterns = [
    path('', include(router.urls)),
]

__all__ = ['PacienteViewSet', 'urlpatterns']
