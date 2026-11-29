"""
Controlador de Endpoints para Emisión y Gestión de Tickets.
"""
import hashlib
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import connection, models, transaction
from django.urls import path, include
from django.utils import timezone
from rest_framework import viewsets, status
from rest_framework.decorators import action
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.routers import DefaultRouter
from rest_framework.permissions import IsAuthenticated
from rest_framework.exceptions import ValidationError

from app.core.permissions import RolePorAccion
from app.core.validators import validar_formato_fecha
from app.models.ticket import (
    Ticket,
    TicketEstudios,
    NotificacionAdmision,
    EstadoTicket,
    EstadoEstudio,
    OrigenEstudio,
)
from app.models.user import RolPersonal
from app.models.studies import Estudios
from app.schemas.ticket import (
    TicketCreateSerializer,
    TicketDetailSerializer,
    TicketHistorialDetailSerializer,
    NotificacionAdmisionSerializer,
)
from app.services.ticket_service import TicketService
from app.services.audit_service import AuditService, enmascarar_dni
from app.services.reception_service import ReceptionService
from app.models.audit import AccionAuditoria, ResultadoAuditoria, CategoriaAuditoria
from app.services.triage_service import construir_orden_prioridad_case

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer


def _acquire_daily_totem_lock(fecha_local, num_totem: str) -> None:
    """Adquiere un advisory lock transaccional diario por número de llamado en PostgreSQL."""
    if connection.vendor != 'postgresql' or not num_totem:
        return
    key_raw = f"sgtp-ticket:{fecha_local.isoformat()}:{num_totem.strip().lower()}"
    lock_id = int.from_bytes(
        hashlib.blake2b(key_raw.encode('utf-8'), digest_size=8).digest(),
        'big',
        signed=True,
    )
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s)", [lock_id])


def _emitir_ws_grupos(groups, event_name: str, action: str, data: dict) -> None:
    """Emite un evento WebSocket estructurado hacia los grupos indicados."""
    channel_layer = get_channel_layer()
    if not channel_layer:
        return
    payload = {
        'type': 'broadcast_event',
        'payload': {
            'event': event_name,
            'action': action,
            'data': data,
        }
    }
    for group in groups:
        async_to_sync(channel_layer.group_send)(group, payload)


def notificar_eventos_ticket(ticket_instance, accion='NEW_TICKET'):
    """
    Notifica a varios consumidores (Jefa, Pantallas de Espera, Boxes, Reportes)
    sobre la creación o cambio de un ticket sin duplicar mensajes por grupo.
    """
    channel_layer = get_channel_layer()
    if not channel_layer:
        return

    data = TicketDetailSerializer(ticket_instance).data
    payload_ticket = {
        'type': 'broadcast_event',
        'payload': {
            'event': 'TICKET_CREATED',
            'action': accion,
            'data': data
        }
    }
    payload_queue = {
        'type': 'broadcast_event',
        'payload': {
            'event': 'QUEUE_UPDATED',
            'action': 'TICKET_CREATED',
            'data': data
        }
    }

    # 1. Monitor Operativo (Jefatura)
    async_to_sync(channel_layer.group_send)('sgtp_monitor_operativo', payload_ticket)

    # 2. Cola Multibox (un único mensaje consolidado)
    async_to_sync(channel_layer.group_send)('sgtp_queue_live', payload_queue)

    # 3. Admisión y Técnicos (Últimos ingresos)
    async_to_sync(channel_layer.group_send)('sgtp_tickets_live', payload_ticket)

    # 4. Reportes (Secretaría / Jefa): solo señal de recarga sin PHI
    payload_reports = {
        'type': 'broadcast_event',
        'payload': {
            'event': 'REFRESH_REPORTS',
            'action': 'REFRESH_REPORTS',
        }
    }
    async_to_sync(channel_layer.group_send)('sgtp_reports_live', payload_reports)


class TicketViewSet(viewsets.ModelViewSet):
    """
    Emisión, gestión y monitoreo de Tickets.
    - Creación en Admisión.
    - Edición protegida por ventana de 24 horas y rol 'Jefa'.
    - Borrado lógico (Soft-Delete).
    """
    queryset = Ticket.objects.all().select_related(
        'paciente',
        'personal_admision',
        'box_actual'
    ).prefetch_related(
        'estudios__estudio',
        'asignaciones_historial__personal',
        'asignaciones_historial__box'
    )
    permission_classes = [IsAuthenticated, RolePorAccion]
    roles_por_accion = {
        'list': {RolPersonal.ADMISION, RolPersonal.BOX, RolPersonal.JEFA, RolPersonal.ADMIN},
        'cola_espera': {RolPersonal.ADMISION, RolPersonal.BOX, RolPersonal.JEFA, RolPersonal.ADMIN},
        'retrieve': {RolPersonal.ADMISION, RolPersonal.BOX, RolPersonal.JEFA, RolPersonal.ADMIN},
        'create': {RolPersonal.ADMISION, RolPersonal.JEFA, RolPersonal.ADMIN},
        'notificaciones_estudios': {RolPersonal.ADMISION, RolPersonal.JEFA, RolPersonal.ADMIN},
        'marcar_todas_notificaciones_leidas': {RolPersonal.ADMISION, RolPersonal.JEFA, RolPersonal.ADMIN},
        'marcar_etiquetas_impresas': {RolPersonal.ADMISION, RolPersonal.JEFA, RolPersonal.ADMIN},
        'update': {RolPersonal.JEFA, RolPersonal.ADMIN},
        'partial_update': {RolPersonal.JEFA, RolPersonal.ADMIN},
        'destroy': {RolPersonal.JEFA, RolPersonal.ADMIN},
        'rendimiento_personal': {RolPersonal.JEFA, RolPersonal.ADMIN},
        'resumen_estudios': {RolPersonal.JEFA, RolPersonal.ADMIN},
        'tickets_por_personal': {RolPersonal.JEFA, RolPersonal.ADMIN},
    }

    def get_queryset(self):
        qs = super().get_queryset().filter(is_deleted=False)
        if self.action == 'list':
            fecha_param = self.request.query_params.get('fecha')
            if fecha_param:
                fecha_limpia = fecha_param.strip()
                fecha_obj = (
                    timezone.localdate()
                    if fecha_limpia.lower() == 'hoy'
                    else validar_formato_fecha(fecha_limpia)
                )
                if fecha_obj:
                    inicio_dia, fin_dia = TicketService.obtener_rango_dia_art(fecha_obj)
                    qs = qs.filter(fecha_hora_admision__range=(inicio_dia, fin_dia))

            por_atender = self.request.query_params.get('por_atender')
            es_rol_box = getattr(self.request.user, 'rol', None) == RolPersonal.BOX
            if por_atender in ('true', '1', 'True') or es_rol_box:
                qs = qs.filter(estado__in=[EstadoTicket.PENDIENTE, EstadoTicket.EN_ATENCION])
            else:
                estado_param = self.request.query_params.get('estado')
                if estado_param:
                    estados = [e.strip() for e in estado_param.split(',') if e.strip()]
                    if estados:
                        qs = qs.filter(estado__in=estados)

            all_today = self.request.query_params.get('all_today')
            if all_today in ('true', '1', 'True') and fecha_param:
                qs = qs.order_by('-fecha_hora_admision', '-id_ticket')
        return qs

    def list(self, request: Request, *args, **kwargs) -> Response:
        fecha_param = request.query_params.get('fecha')
        all_today = request.query_params.get('all_today')
        if fecha_param and all_today in ('true', '1', 'True'):
            queryset = self.filter_queryset(self.get_queryset())[:1000]
            serializer = self.get_serializer(queryset, many=True)
            return Response(serializer.data)
        return super().list(request, *args, **kwargs)

    def get_serializer_class(self):
        if self.action in ['create', 'update', 'partial_update']:
            return TicketCreateSerializer
        if self.action == 'retrieve':
            return TicketHistorialDetailSerializer
        return TicketDetailSerializer

    @transaction.atomic
    def perform_create(self, serializer) -> None:
        # Obtenemos los estudios antes de extraerlos
        estudios_ids = serializer.validated_data.get('estudios_ids', [])

        # Si la lista está vacía (no mandaron estudios), cortamos la ejecución y devolvemos error 400
        if not estudios_ids:
            raise ValidationError({
                "detail": "No se puede admitir a un paciente ni crear un ticket sin seleccionar al menos un estudio."
            })

        estudios_ids = serializer.validated_data.pop('estudios_ids', [])
        reservation_token = str(serializer.validated_data.pop('reservation_token', '') or '').strip()
        num_totem = serializer.validated_data.get('num_totem', '')
        hoy_local = timezone.localdate()

        _acquire_daily_totem_lock(hoy_local, num_totem)
        try:
            TicketService.validar_unicidad_diaria_num_totem(
                num_totem=num_totem,
                reservation_token=reservation_token,
                fecha_consulta=hoy_local,
            )
        except DjangoValidationError as exc:
            detail = exc.message_dict if hasattr(exc, 'message_dict') else {'num_totem': exc.messages}
            raise ValidationError(detail, code='duplicate_call_number')

        ticket = serializer.save(personal_admision=self.request.user)

        # Asociar estudios seleccionados
        if estudios_ids:
            estudios_queryset = list(Estudios.objects.filter(id__in=estudios_ids, activo=True))
            for estudio in estudios_queryset:
                TicketEstudios.objects.create(ticket=ticket, estudio=estudio)

        # Consumir reserva manual si corresponde y finalizar turno de recepción atómicamente
        ReceptionService.consumir_reserva_manual(ticket.num_totem, reservation_token)
        paciente_obj = getattr(ticket, 'paciente', None)
        paciente_dni = getattr(paciente_obj, 'dni', None)
        ReceptionService.finalizar_por_numero(numero_llamado=ticket.num_totem, dni=paciente_dni)

    def create(self, request: Request, *args, **kwargs) -> Response:
        with transaction.atomic():
            serializer = self.get_serializer(data=request.data)
            serializer.is_valid(raise_exception=True)
            self.perform_create(serializer)
            ticket = serializer.instance

        # Notificar al WebSocket la creación del ticket (Cola, Boxes, Jefatura y Reportes)
        notificar_eventos_ticket(ticket, 'NEW_TICKET')
        paciente_obj = getattr(ticket, 'paciente', None)
        paciente_dni = getattr(paciente_obj, 'dni', None)

        dni_enmascarado = enmascarar_dni(paciente_dni)

        AuditService.registrar_evento(
            accion=AccionAuditoria.TICKET_CREADO,
            categoria=CategoriaAuditoria.ADMISION,
            usuario=request.user,
            resultado=ResultadoAuditoria.EXITO,
            descripcion=(
                f"Finalización en Admisión (Ticket emitido) — Turno {ticket.num_totem} "
                f"({ticket.clasificacion_triage}) · DNI: {dni_enmascarado}"
            )[:255],
            entidad_tipo='Ticket',
            entidad_id=ticket.pk,
            metadata={
                'sector': 'admision',
                'num_totem': ticket.num_totem,
                'turno': ticket.num_totem,
                'ticket': ticket.num_totem,
                'dni_enmascarado': dni_enmascarado,
                'triage': ticket.clasificacion_triage,
                'paciente_id': ticket.paciente_id,
            },
            request=request
        )

        headers = self.get_success_headers(serializer.data)
        return Response(TicketDetailSerializer(ticket).data, status=status.HTTP_201_CREATED, headers=headers)

    def update(self, request: Request, *args, **kwargs) -> Response:
        """Aplica la regla de inmutabilidad de 24h y exclusividad para el rol 'Jefa'."""
        partial = kwargs.pop('partial', False)
        instance = self.get_object()

        # Validación e inmutabilidad en la capa de servicio
        ticket_modificado = TicketService.actualizar_ticket(
            ticket_id=instance.pk,
            usuario=request.user,
            datos=request.data
        )

        ticket_data = TicketDetailSerializer(ticket_modificado).data
        _emitir_ws_grupos(
            ('sgtp_tickets_live',),
            'TICKET_UPDATED',
            'TICKET_UPDATED',
            {
                'ticket_id': str(ticket_modificado.id_ticket),
                'ticket': ticket_data,
            },
        )

        AuditService.registrar_evento(
            accion=AccionAuditoria.TICKET_EDITADO,
            usuario=request.user,
            resultado=ResultadoAuditoria.EXITO,
            descripcion=f'Modificación de Ticket {ticket_modificado.num_totem}',
            entidad_tipo='Ticket',
            entidad_id=ticket_modificado.pk,
            metadata={
                'ticket': ticket_modificado.num_totem,
                'estado': ticket_modificado.estado,
            },
            request=request
        )

        return Response(ticket_data, status=status.HTTP_200_OK)

    @action(
        detail=False,
        methods=['get'],
        url_path='notificaciones-estudios',
    )
    def notificaciones_estudios(self, request: Request) -> Response:
        """
        Retorna notificaciones persistidas Box -> Admisión priorizando no leídas
        y las del día actual (máximo 50).
        """
        unread_count = NotificacionAdmision.objects.filter(leida=False).count()
        unread_list = list(
            NotificacionAdmision.objects.filter(leida=False)
            .select_related('ticket__paciente', 'actor')
            .order_by('-created_at')[:50]
        )
        restante = max(0, 50 - len(unread_list))
        leidas_hoy = []
        if restante > 0:
            inicio_hoy, fin_hoy = TicketService.obtener_rango_dia_art(timezone.localdate())
            leidas_hoy = list(
                NotificacionAdmision.objects.filter(
                    leida=True,
                    created_at__range=(inicio_hoy, fin_hoy),
                )
                .select_related('ticket__paciente', 'actor')
                .order_by('-created_at')[:restante]
            )

        notifs = unread_list + leidas_hoy
        return Response(
            {
                'results': NotificacionAdmisionSerializer(notifs, many=True).data,
                'unread_count': unread_count,
            },
            status=status.HTTP_200_OK,
        )

    @action(
        detail=False,
        methods=['post'],
        url_path='notificaciones-estudios/marcar-todas-leidas',
    )
    def marcar_todas_notificaciones_leidas(self, request: Request) -> Response:
        """Marca todas las notificaciones de estudios pendientes como leídas y sincroniza por WS."""
        ahora = timezone.now()
        marked_count = NotificacionAdmision.objects.filter(leida=False).update(
            leida=True,
            leida_at=ahora,
            leida_por=request.user,
        )
        _emitir_ws_grupos(
            ('sgtp_tickets_live',),
            'NOTIFICATIONS_ALL_READ',
            'NOTIFICATIONS_ALL_READ',
            {
                'marked_count': marked_count,
                'unread_count': 0,
            },
        )
        return Response({'marked_count': marked_count}, status=status.HTTP_200_OK)

    @action(
        detail=True,
        methods=['post'],
        url_path='marcar-etiquetas-impresas',
    )
    def marcar_etiquetas_impresas(self, request: Request, pk: str = None) -> Response:
        """
        Registra en BD las etiquetas impresas de un ticket, auto-marca como leídas
        sus notificaciones asociadas si ya no quedan etiquetas pendientes/modificadas,
        y emite sincronización en tiempo real a Admisión.
        """
        raw_ids = request.data.get('study_ids') if isinstance(request.data, dict) else None
        if not isinstance(raw_ids, list) or not raw_ids:
            raise ValidationError({'study_ids': 'Debe proporcionar una lista no vacía de IDs de estudios del ticket.'})

        try:
            study_ids = [int(sid) for sid in raw_ids]
        except (TypeError, ValueError):
            raise ValidationError({'study_ids': 'Los IDs de estudios deben ser enteros válidos.'})

        ahora = timezone.now()
        with transaction.atomic():
            ticket = Ticket.objects.select_for_update().get(pk=self.get_object().pk, is_deleted=False)
            estudios_a_marcar = list(
                TicketEstudios.objects.select_for_update()
                .filter(ticket=ticket, id__in=study_ids)
                .exclude(estado=EstadoEstudio.CANCELADO)
            )
            marked_study_ids = []
            for te in estudios_a_marcar:
                te.etiqueta_impresa = True
                te.etiqueta_impresa_at = ahora
                te.etiqueta_impresa_por = request.user
                te.save(update_fields=['etiqueta_impresa', 'etiqueta_impresa_at', 'etiqueta_impresa_por'])
                marked_study_ids.append(te.id)

            quedan_pendientes_totales = ticket.estudios.exclude(
                estado=EstadoEstudio.CANCELADO
            ).filter(etiqueta_impresa=False).exists()
            quedan_modificados_pendientes = ticket.estudios.exclude(
                estado=EstadoEstudio.CANCELADO
            ).filter(
                models.Q(origen=OrigenEstudio.BOX) | models.Q(fecha_hora_modificacion__isnull=False),
                etiqueta_impresa=False,
            ).exists()

            notifications_marked_read = []
            if not quedan_pendientes_totales or not quedan_modificados_pendientes:
                notifs_pendientes = list(
                    NotificacionAdmision.objects.select_for_update()
                    .filter(ticket=ticket, leida=False)
                )
                if notifs_pendientes:
                    notifications_marked_read = [n.id for n in notifs_pendientes]
                    NotificacionAdmision.objects.filter(id__in=notifications_marked_read).update(
                        leida=True,
                        leida_at=ahora,
                        leida_por=request.user,
                    )

        ticket_refreshed = self.get_queryset().get(pk=ticket.pk)
        ticket_data = TicketHistorialDetailSerializer(ticket_refreshed).data

        _emitir_ws_grupos(
            ('sgtp_tickets_live',),
            'TICKET_LABELS_PRINTED',
            'TICKET_LABELS_PRINTED',
            {
                'ticket_id': str(ticket_refreshed.id_ticket),
                'marked_study_ids': marked_study_ids,
                'notifications_marked_read': notifications_marked_read,
                'ticket': ticket_data,
            },
        )
        if notifications_marked_read:
            unread_count = NotificacionAdmision.objects.filter(leida=False).count()
            _emitir_ws_grupos(
                ('sgtp_tickets_live',),
                'NOTIFICATION_READ',
                'NOTIFICATION_READ',
                {
                    'ticket_id': str(ticket_refreshed.id_ticket),
                    'notification_ids': notifications_marked_read,
                    'unread_count': unread_count,
                },
            )

        return Response(
            {
                'ticket': ticket_data,
                'marked_study_ids': marked_study_ids,
                'notifications_marked_read': notifications_marked_read,
            },
            status=status.HTTP_200_OK,
        )

    def perform_destroy(self, instance: Ticket) -> None:
        """Borrado lógico asistencial."""
        instance.delete()

    @action(detail=False, methods=['get'], url_path='cola-espera')
    def cola_espera(self, request: Request) -> Response:
        """
        Devuelve los tickets pendientes ordenados según la prioridad asistencial y FIFO.
        """
        orden_medico = construir_orden_prioridad_case()
        tickets_pendientes = (
            Ticket.objects.filter(estado=EstadoTicket.PENDIENTE, is_deleted=False)
            .annotate(prioridad_peso=orden_medico)
            .order_by('prioridad_peso', 'fecha_hora_admision')
            .select_related('paciente', 'personal_admision')
            .prefetch_related('estudios__estudio')[:500]
        )
        serializer = TicketDetailSerializer(tickets_pendientes, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @action(
        detail=False,
        methods=['get'],
        url_path='rendimiento-personal',
    )
    def rendimiento_personal(self, request: Request) -> Response:
        """
        Calcula y retorna la carga y pacientes atendidos o tickets emitidos por personal en una jornada.
        Parámetro opcional: ?fecha=YYYY-MM-DD
        Permiso exclusivo: Admin y Jefa.
        """
        fecha = validar_formato_fecha(request.query_params.get('fecha'))
        datos = TicketService.obtener_rendimiento_personal(
            fecha_consulta=fecha,
            solicitante=request.user,
        )
        return Response(datos, status=status.HTTP_200_OK)

    @action(
        detail=False,
        methods=['get'],
        url_path='resumen-estudios',
    )
    def resumen_estudios(self, request: Request) -> Response:
        """
        Retorna la cantidad de cada estudio médico realizado en la jornada.
        Parámetros opcionales: ?fecha=YYYY-MM-DD, ?search=..., ?top=5
        Permiso exclusivo: Admin y Jefa.
        """
        fecha = validar_formato_fecha(request.query_params.get('fecha'))
        search = request.query_params.get('search')
        top = request.query_params.get('top')
        datos = TicketService.obtener_resumen_estudios(
            fecha_consulta=fecha,
            search=search,
            top=top
        )
        return Response(datos, status=status.HTTP_200_OK)

    @action(
        detail=False,
        methods=['get'],
        url_path=r'personal/(?P<personal_id>\d+)',
    )
    def tickets_por_personal(self, request: Request, personal_id: str = None) -> Response:
        """
        Retorna los tickets asistenciales emitidos o atendidos por un integrante del personal.
        Parámetros opcionales: ?fecha=YYYY-MM-DD, ?tipo=admision|box
        Permiso exclusivo: Admin y Jefa.
        """
        pid = personal_id or request.query_params.get('personal_id')
        if not pid:
            return Response(
                {"detail": "Debe especificar el identificador del personal."},
                status=status.HTTP_400_BAD_REQUEST
            )
        fecha = validar_formato_fecha(request.query_params.get('fecha'))
        tipo = request.query_params.get('tipo')
        try:
            datos = TicketService.obtener_tickets_por_personal(
                personal_id=int(pid),
                fecha_consulta=fecha,
                tipo=tipo,
                solicitante=request.user,
            )
            return Response(datos, status=status.HTTP_200_OK)
        except Exception as e:
            from django.core.exceptions import ObjectDoesNotExist
            if isinstance(e, ObjectDoesNotExist):
                return Response({"detail": str(e)}, status=status.HTTP_404_NOT_FOUND)
            raise e


app_name = 'tickets_endpoints'

router = DefaultRouter()
router.register(r'', TicketViewSet, basename='tickets')

urlpatterns = [
    path(
        'personal/<int:personal_id>/',
        TicketViewSet.as_view({'get': 'tickets_por_personal'}),
        name='tickets-por-personal'
    ),
    path('', include(router.urls)),
]

__all__ = [
    'TicketViewSet',
    'router',
    'urlpatterns',
]
