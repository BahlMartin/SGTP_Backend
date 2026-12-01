"""
Controlador de Endpoints para Gestión y Operativa de Boxes de Atención.
"""
from django.urls import path, include
from django.db import transaction
from django.core.exceptions import ValidationError as DjangoValidationError
from django.utils import timezone
from rest_framework import viewsets, status
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError as DRFValidationError
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.routers import DefaultRouter
from rest_framework.permissions import IsAuthenticated

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer

from app.models.box import (
    Box,
    AsignacionesBox,
    EstadoBox,
    MotivoCierreBox,
)
from app.models.user import RolPersonal
from app.schemas.box import (
    BoxSerializer,
    AsignacionesBoxSerializer,
    CerrarAtencionSerializer,
    ModificarEstudiosBoxSerializer,
)
from app.schemas.ticket import (
    TicketDetailSerializer,
    TicketHistorialDetailSerializer,
    NotificacionAdmisionSerializer,
)
from app.models.ticket import Ticket
from app.services.triage_service import TriageService
from app.services.audit_service import AuditService, enmascarar_dni
from app.models.audit import AccionAuditoria, ResultadoAuditoria, CategoriaAuditoria
from app.core.permissions import RolePorAccion, IsJefaRole
from app.services.ticket_service import TicketService
from app.services.monitor_service import MonitorService
from app.services.push_service import PushService


def _extraer_traza_paciente(ticket: Ticket | None) -> tuple[str, str, int | None]:
    """Extrae (num_totem, dni_enmascarado, paciente_id) de un Ticket para auditoría sin PHI en claro."""
    if not ticket:
        return '—', '—', None
    turno_str = str(getattr(ticket, 'num_totem', '') or '').strip() or '—'
    paciente = getattr(ticket, 'paciente', None)
    dni_enmascarado = enmascarar_dni(getattr(paciente, 'dni', None)) if paciente else '—'
    paciente_id = getattr(ticket, 'paciente_id', None)
    return turno_str, dni_enmascarado, paciente_id


def notificar_actualizacion_reportes():
    """
    Obliga a las vistas de Reportes (Secretaría / Jefa) a actualizarse
    cuando ocurre un evento significativo (ej. cierre de atención).
    """
    channel_layer = get_channel_layer()
    payload = {
        'type': 'broadcast_event',
        'payload': {
            'event': 'REFRESH_REPORTS',
            'action': 'REFRESH_REPORTS',
            'mensaje': 'Nuevos datos estadísticos disponibles'
        }
    }
    async_to_sync(channel_layer.group_send)('sgtp_reports_live', payload)
    async_to_sync(channel_layer.group_send)('sgtp_monitor_operativo', payload)


def notificar_monitor_operativo_box(box_instance):
    """
    Emite al WebSocket tanto a Jefatura como a Boxes en línea.
    """
    channel_layer = get_channel_layer()
    payload = {
        'type': 'broadcast_event',
        'payload': {
            'event': 'BOX_UPDATED',
            'action': 'UPDATE_BOX',
            'data': BoxSerializer(box_instance).data
        }
    }
    async_to_sync(channel_layer.group_send)('sgtp_monitor_operativo', payload)
    async_to_sync(channel_layer.group_send)('sgtp_boxes_live', payload)


def notificar_actualizacion_estudios_laboratorio(ticket=None):
    """
    Notifica a Jefatura que los estudios de laboratorio han sido consolidados y finalizados
    tras el cierre de atención en Box (cerrar-atencion), ya que el técnico de box es la
    última persona que decide qué estudios se realizan al paciente.
    """
    channel_layer = get_channel_layer()
    payload = {
        'type': 'broadcast_event',
        'payload': {
            'event': 'LAB_STUDIES_UPDATED',
            'action': 'REFRESH_LAB_STUDIES',
            'ticket_id': str(ticket.id_ticket) if ticket and hasattr(ticket, 'id_ticket') else None
        }
    }
    async_to_sync(channel_layer.group_send)('sgtp_lab_live', payload)
    async_to_sync(channel_layer.group_send)('sgtp_monitor_operativo', payload)


class BoxViewSet(viewsets.ModelViewSet):
    """
    Gestión operativa de Boxes de atención asistencial.
    """
    queryset = Box.objects.all().select_related('personal_actual').order_by('numero')
    serializer_class = BoxSerializer
    permission_classes = [IsAuthenticated, RolePorAccion]
    roles_por_accion = {
        'list': {RolPersonal.BOX, RolPersonal.JEFA, RolPersonal.ADMIN},
        'retrieve': {RolPersonal.BOX, RolPersonal.JEFA, RolPersonal.ADMIN},
        'estado_general': {RolPersonal.BOX, RolPersonal.JEFA, RolPersonal.ADMIN},
        'create': {RolPersonal.JEFA, RolPersonal.ADMIN},
        'destroy': {RolPersonal.JEFA, RolPersonal.ADMIN},
        'update': {RolPersonal.BOX, RolPersonal.JEFA, RolPersonal.ADMIN},
        'partial_update': {RolPersonal.BOX, RolPersonal.JEFA, RolPersonal.ADMIN},
        'tomar_box': {RolPersonal.BOX, RolPersonal.JEFA, RolPersonal.ADMIN},
        'llamar_siguiente': {RolPersonal.BOX, RolPersonal.JEFA, RolPersonal.ADMIN},
        'rellamar': {RolPersonal.BOX, RolPersonal.JEFA, RolPersonal.ADMIN},
        'modificar_estudios': {RolPersonal.BOX, RolPersonal.JEFA, RolPersonal.ADMIN},
        'cerrar_atencion': {RolPersonal.BOX, RolPersonal.JEFA, RolPersonal.ADMIN},
    }

    def perform_update(self, serializer):
        user = self.request.user
        instance = serializer.instance
        nuevo_estado = serializer.validated_data.get('estado', instance.estado if instance else None)
        estado_anterior = instance.estado if instance else None

        es_rol_box = (
            user.is_authenticated
            and getattr(user, 'rol', None) == RolPersonal.BOX
            and not getattr(user, 'is_superuser', False)
        )

        if es_rol_box:
            campos_prohibidos = set(serializer.validated_data.keys()) - {'estado'}
            if campos_prohibidos:
                campos_modificados = [
                    f for f in campos_prohibidos
                    if self.request.method == 'PATCH' or serializer.validated_data.get(f) != getattr(instance, f)
                ]
                if campos_modificados:
                    raise PermissionDenied(
                        "Un Técnico de Box solo puede modificar el estado operativo del box."
                    )
                for f in campos_prohibidos:
                    serializer.validated_data.pop(f, None)

            if (
                estado_anterior == EstadoBox.FUERA_DE_SERVICIO
                or nuevo_estado == EstadoBox.FUERA_DE_SERVICIO
            ) and (nuevo_estado != estado_anterior or estado_anterior == EstadoBox.FUERA_DE_SERVICIO):
                raise PermissionDenied(
                    "Solo la Jefa de Laboratorio puede habilitar o poner fuera de servicio un box."
                )

        if (
            estado_anterior == EstadoBox.EN_ATENCION
            and nuevo_estado != EstadoBox.EN_ATENCION
            and instance is not None
            and AsignacionesBox.objects.filter(box=instance, fecha_hora_final__isnull=True).exists()
        ):
            raise DRFValidationError({
                'detail': 'No puede cambiar el estado del box mientras tiene un paciente en atención. Finalice o cancele la atención actual primero.'
            })

        box = serializer.save()

        # Si un técnico pone el box en disponible o en pausa, vincularlo liberando otros boxes
        if box.estado in (EstadoBox.DISPONIBLE, EstadoBox.EN_PAUSA) and es_rol_box:
            Box.objects.filter(personal_actual=user).exclude(pk=box.pk).update(personal_actual=None)
            if box.personal_actual != user:
                box.personal_actual = user
                box.save(update_fields=['personal_actual'])

        # Notificar al WebSocket sobre el cambio de estado
        notificar_monitor_operativo_box(box)

    @action(detail=True, methods=['post'], url_path='tomar-box')
    def tomar_box(self, request: Request, pk: str = None) -> Response:
        """
        Asigna inmediatamente al técnico solicitante al box físico seleccionado,
        liberando cualquier otro box previo para garantizar exclusividad 1 a 1.
        Si el box se encuentra 'Fuera de servicio', conserva dicho estado hasta que la Jefa lo habilite.
        """
        box = self.get_object()
        personal = request.user
        es_jefa_o_admin = (
            getattr(personal, 'rol', None) in (RolPersonal.JEFA, RolPersonal.ADMIN)
            or getattr(personal, 'is_superuser', False)
        )

        with transaction.atomic():
            box = Box.objects.select_for_update().get(pk=box.pk)
            if not es_jefa_o_admin:
                if box.estado == EstadoBox.EN_ATENCION or (
                    box.personal_actual_id is not None
                    and box.personal_actual_id != personal.pk
                    and getattr(box.personal_actual, 'activo', True)
                ):
                    raise PermissionDenied(
                        f"El Box {box.numero} se encuentra ocupado por otro técnico o en atención."
                    )

            tiene_otra_atencion = (
                Box.objects.filter(personal_actual=personal, estado=EstadoBox.EN_ATENCION)
                .exclude(pk=box.pk)
                .exists()
                or AsignacionesBox.objects.filter(personal=personal, fecha_hora_final__isnull=True)
                .exclude(box=box)
                .exists()
            )
            if tiene_otra_atencion:
                return Response(
                    {"detail": "Tiene una atención abierta sin cerrar en otro Box. Finalícela antes de cambiar de Box."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            # Liberar al personal de cualquier otro box previo y notificar a WS
            boxes_previos = list(Box.objects.filter(personal_actual=personal).exclude(pk=box.pk))
            if boxes_previos:
                Box.objects.filter(personal_actual=personal).exclude(pk=box.pk).update(personal_actual=None)
                for b_prev in boxes_previos:
                    b_prev.personal_actual = None
                    notificar_monitor_operativo_box(b_prev)

            box.personal_actual = personal
            box.save(update_fields=['personal_actual'])

        # Notificar al WebSocket que un técnico se posicionó en el box
        notificar_monitor_operativo_box(box)

        AuditService.registrar_evento(
            accion=AccionAuditoria.BOX_TOMADO,
            usuario=personal,
            resultado=ResultadoAuditoria.EXITO,
            descripcion=f'Toma de posesión de Box {box.numero}',
            entidad_tipo='Box',
            entidad_id=box.numero,
            metadata={'box': f'Box {box.numero}'},
            request=request
        )

        return Response(self.get_serializer(box).data, status=status.HTTP_200_OK)

    @action(detail=True, methods=['post'], url_path='llamar-siguiente')
    def llamar_siguiente(self, request: Request, pk: str = None) -> Response:
        """
        Llama al siguiente paciente disponible según el algoritmo multibox,
        o convoca directamente a un paciente específico si se envía 'ticket_id' (ignorando triage).
        Box 1 prioriza Discapacidad; Boxes 2..N excluyen Discapacidad.
        Ejecución atómica con select_for_update(skip_locked=True).
        """
        box = self.get_object()
        ticket_id = request.data.get('ticket_id') if isinstance(request.data, dict) else None

        try:
            ticket, asignacion = TriageService.llamar_siguiente_paciente(
                box_id=box.id,
                personal=request.user,
                ticket_id=ticket_id
            )
        except DjangoValidationError as e:
            detail_msg = e.messages[0] if hasattr(e, 'messages') and e.messages else str(e)
            return Response({"detail": detail_msg}, status=status.HTTP_400_BAD_REQUEST)

        if not ticket:
            return Response(
                {
                    "mensaje": "No hay pacientes en cola de espera pendientes de atención para este Box.",
                    "box": self.get_serializer(box).data,
                    "ticket": None
                },
                status=status.HTTP_200_OK
            )

        # Notificamos a la cola de espera, tickets y monitor de jefatura que este ticket ya fue llamado
        channel_layer = get_channel_layer()
        ticket_serialized = TicketDetailSerializer(ticket).data
        if channel_layer:
            llamado_payload = {
                'type': 'broadcast_event',
                'payload': {
                    'event': 'TICKET_LLAMADO',
                    'action': 'TICKET_LLAMADO',
                    'data': {
                        'ticket_id': str(ticket.id_ticket),
                        'box_numero': box.numero,
                        'llamado': ticket.num_totem,
                        'ticket': ticket_serialized
                    }
                }
            }
            async_to_sync(channel_layer.group_send)('sgtp_queue_live', llamado_payload)
            async_to_sync(channel_layer.group_send)('sgtp_monitor_operativo', llamado_payload)

            ticket_updated_payload = {
                'type': 'broadcast_event',
                'payload': {
                    'event': 'TICKET_UPDATED',
                    'action': 'TICKET_LLAMADO',
                    'data': {
                        'ticket_id': str(ticket.id_ticket),
                        'box_numero': box.numero,
                        'llamado': ticket.num_totem,
                        'ticket': ticket_serialized
                    }
                }
            }
            async_to_sync(channel_layer.group_send)('sgtp_tickets_live', ticket_updated_payload)

        # Notificamos a boxes y monitoreo que el box ahora está en atención
        box.refresh_from_db()
        notificar_monitor_operativo_box(box)
        notificar_actualizacion_reportes()
        MonitorService.notificar_llamado_box(ticket, box)

        turno_str, dni_enmascarado, paciente_id = _extraer_traza_paciente(ticket)
        AuditService.registrar_evento(
            accion=AccionAuditoria.PACIENTE_LLAMADO,
            categoria=CategoriaAuditoria.BOX,
            usuario=request.user,
            resultado=ResultadoAuditoria.EXITO,
            descripcion=(
                f"Llamado en Box {box.numero} — Turno {turno_str} · DNI: {dni_enmascarado}"
            )[:255],
            entidad_tipo='Ticket',
            entidad_id=ticket.pk,
            metadata={
                'sector': 'box',
                'box': f'Box {box.numero}',
                'num_totem': turno_str,
                'turno': turno_str,
                'ticket': turno_str,
                'dni_enmascarado': dni_enmascarado,
                'paciente_id': paciente_id,
                'triage': ticket.clasificacion_triage,
            },
            request=request
        )

        return Response(
            {
                "mensaje": f"Paciente llamado con éxito al Box {box.numero}.",
                "ticket": TicketDetailSerializer(ticket).data,
                "asignacion_id": asignacion.id if asignacion else None
            },
            status=status.HTTP_200_OK
        )

    @action(detail=True, methods=['post'], url_path='rellamar')
    def rellamar(self, request: Request, pk: str = None) -> Response:
        """
        Vuelve a llamar en monitor/voz al paciente actualmente en atención en el Box.
        Máximo 3 llamados totales con cooldown mínimo de 5 segundos (HTTP 429).
        """
        box = self.get_object()
        try:
            ticket, box = TriageService.rellamar_paciente_box(
                box_id=box.id,
                personal=request.user,
            )
        except DjangoValidationError as e:
            code = getattr(e, 'code', None)
            detail_msg = e.messages[0] if hasattr(e, 'messages') and e.messages else str(e)
            if code == 'cooldown_active':
                retry_after = getattr(e, 'retry_after', 5)
                return Response(
                    {
                        "detail": detail_msg,
                        "error": detail_msg,
                        "code": "cooldown_active",
                        "retry_after": retry_after,
                    },
                    status=status.HTTP_429_TOO_MANY_REQUESTS,
                )
            return Response(
                {
                    "detail": detail_msg,
                    "error": detail_msg,
                    "code": code or "invalid_recall",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        ticket_serialized = TicketDetailSerializer(ticket).data
        channel_layer = get_channel_layer()
        if channel_layer:
            llamado_payload = {
                'type': 'broadcast_event',
                'payload': {
                    'event': 'TICKET_LLAMADO',
                    'action': 'TICKET_LLAMADO',
                    'data': {
                        'ticket_id': str(ticket.id_ticket),
                        'box_numero': box.numero,
                        'llamado': ticket.num_totem,
                        'intentos_llamado': ticket.intentos_llamado,
                        'ticket': ticket_serialized,
                    }
                }
            }
            async_to_sync(channel_layer.group_send)('sgtp_queue_live', llamado_payload)
            async_to_sync(channel_layer.group_send)('sgtp_monitor_operativo', llamado_payload)

            ticket_updated_payload = {
                'type': 'broadcast_event',
                'payload': {
                    'event': 'TICKET_UPDATED',
                    'action': 'TICKET_LLAMADO',
                    'data': {
                        'ticket_id': str(ticket.id_ticket),
                        'box_numero': box.numero,
                        'llamado': ticket.num_totem,
                        'intentos_llamado': ticket.intentos_llamado,
                        'ticket': ticket_serialized,
                    }
                }
            }
            async_to_sync(channel_layer.group_send)('sgtp_tickets_live', ticket_updated_payload)

        MonitorService.notificar_llamado_box(ticket, box)

        turno_str, dni_enmascarado, paciente_id = _extraer_traza_paciente(ticket)
        AuditService.registrar_evento(
            accion=AccionAuditoria.PACIENTE_RELLAMADO,
            categoria=CategoriaAuditoria.BOX,
            usuario=request.user,
            resultado=ResultadoAuditoria.EXITO,
            descripcion=(
                f"Rellamado ({ticket.intentos_llamado}/{MonitorService.MAX_INTENTOS_LLAMADO}) en Box {box.numero} — "
                f"Turno {turno_str} · DNI: {dni_enmascarado}"
            )[:255],
            entidad_tipo='Ticket',
            entidad_id=ticket.pk,
            metadata={
                'sector': 'box',
                'box': f'Box {box.numero}',
                'num_totem': turno_str,
                'turno': turno_str,
                'ticket': turno_str,
                'dni_enmascarado': dni_enmascarado,
                'paciente_id': paciente_id,
                'intentos_llamado': ticket.intentos_llamado,
            },
            request=request,
        )

        return Response(
            {
                "mensaje": f"Paciente rellamado ({ticket.intentos_llamado}/{MonitorService.MAX_INTENTOS_LLAMADO}) al Box {box.numero}.",
                "ticket": ticket_serialized,
            },
            status=status.HTTP_200_OK,
        )

    @action(detail=True, methods=['post'], url_path='modificar-estudios')
    def modificar_estudios(self, request: Request, pk: str = None) -> Response:
        """
        Modifica los estudios de la orden médica durante la atención en Box:
        - Cancela estudios erróneos con motivo y auditoría.
        - Agrega nuevos estudios solicitados.
        """
        box = self.get_object()
        serializer = ModificarEstudiosBoxSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            resultado = TriageService.modificar_estudios_atencion(
                box_id=box.id,
                personal=request.user,
                cancelar_estudios=serializer.validated_data.get('cancelar_estudios', []),
                agregar_estudios=serializer.validated_data.get('agregar_estudios', []),
                include_notification=True,
            )
        except DjangoValidationError as e:
            detail_msg = e.messages[0] if hasattr(e, 'messages') and e.messages else str(e)
            return Response({"detail": detail_msg}, status=status.HTTP_400_BAD_REQUEST)

        ticket = resultado['ticket']
        cambios = resultado.get('cambios', [])

        ticket = (
            Ticket.objects.select_related('paciente', 'personal_admision', 'box_actual')
            .prefetch_related(
                'estudios__estudio',
                'asignaciones_historial__personal',
                'asignaciones_historial__box',
            )
            .get(pk=ticket.pk)
        )

        if cambios:
            channel_layer = get_channel_layer()
            if channel_layer:
                studies_updated_payload = {
                    'type': 'broadcast_event',
                    'payload': {
                        'event': 'TICKET_STUDIES_UPDATED',
                        'action': 'TICKET_STUDIES_UPDATED',
                        'ticket_id': str(ticket.id_ticket),
                        'box_numero': box.numero,
                    },
                }
                async_to_sync(channel_layer.group_send)('sgtp_tickets_live', studies_updated_payload)
                async_to_sync(channel_layer.group_send)('sgtp_monitor_operativo', studies_updated_payload)

        AuditService.registrar_evento(
            accion=AccionAuditoria.ESTUDIOS_MODIFICADOS,
            usuario=request.user,
            resultado=ResultadoAuditoria.EXITO,
            descripcion=f'Modificación de estudios en Box {box.numero} para Ticket {ticket.num_totem}',
            entidad_tipo='Ticket',
            entidad_id=ticket.pk,
            metadata={
                'ticket': ticket.num_totem,
                'box': f'Box {box.numero}',
                'estudios_cancelados': len(serializer.validated_data.get('cancelar_estudios', [])),
                'estudios_agregados': len(serializer.validated_data.get('agregar_estudios', []))
            },
            request=request
        )

        return Response(
            {
                "mensaje": f"Estudios del ticket actualizados correctamente en Box {box.numero}.",
                "ticket": TicketDetailSerializer(ticket).data,
                "notificacion": None,
            },
            status=status.HTTP_200_OK
        )

    @action(detail=True, methods=['post'], url_path='cerrar-atencion')
    def cerrar_atencion(self, request: Request, pk: str = None) -> Response:
        """
        Finaliza o cancela la atención en curso en el Box y lo deja en estado 'Disponible'.
        """
        box = self.get_object()
        serializer = CerrarAtencionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        motivo_cierre = serializer.validated_data.get('motivo_cierre', MotivoCierreBox.FINALIZADO)
        observaciones_cierre = serializer.validated_data.get('observaciones_cierre', '')

        try:
            asignacion = TriageService.cerrar_atencion(
                box_id=box.id,
                personal=request.user,
                motivo_cierre=motivo_cierre,
                observaciones_cierre=observaciones_cierre
            )
        except DjangoValidationError as e:
            detail_msg = e.messages[0] if hasattr(e, 'messages') and e.messages else str(e)
            return Response({"detail": detail_msg}, status=status.HTTP_400_BAD_REQUEST)

        # Refrescar box
        box.refresh_from_db()

        # Notificar al WebSocket que el box volvió a estar disponible
        notificar_monitor_operativo_box(box)
        # Notifica a Secretaría/Jefa que las estadísticas (Atendidos, Cancelados, Espera Promedio) cambiaron
        notificar_actualizacion_reportes()
        # Si fue atención finalizada (no cancelada por ausencia), notificar estudios de laboratorio
        if motivo_cierre != MotivoCierreBox.CANCELADO:
            notificar_actualizacion_estudios_laboratorio(ticket=getattr(asignacion, 'ticket', None))

        ticket_instancia = None
        if asignacion and asignacion.ticket_id:
            ticket_instancia = Ticket.objects.select_related(
                'paciente', 'personal_admision', 'box_actual'
            ).prefetch_related(
                'estudios__estudio',
                'asignaciones_historial__personal',
                'asignaciones_historial__box'
            ).filter(pk=asignacion.ticket_id).first()

        es_cancelado = (motivo_cierre == MotivoCierreBox.CANCELADO)
        turno_str, dni_enmascarado, paciente_id = _extraer_traza_paciente(ticket_instancia)
        AuditService.registrar_evento(
            accion=AccionAuditoria.ATENCION_CANCELADA if es_cancelado else AccionAuditoria.ATENCION_FINALIZADA,
            categoria=CategoriaAuditoria.BOX,
            usuario=request.user,
            resultado=ResultadoAuditoria.EXITO,
            descripcion=(
                f"Atención en Box {box.numero} cancelada — Turno {turno_str} · DNI: {dni_enmascarado}. Motivo: {observaciones_cierre or 'Cancelación en box'}"
                if es_cancelado
                else f"Atención finalizada en Box {box.numero} — Turno {turno_str} · DNI: {dni_enmascarado}"
            )[:255],
            entidad_tipo='Box',
            entidad_id=box.id,
            metadata={
                'sector': 'box',
                'box': f'Box {box.numero}',
                'num_totem': turno_str,
                'turno': turno_str,
                'ticket': turno_str,
                'dni_enmascarado': dni_enmascarado,
                'paciente_id': paciente_id,
                'motivo_cierre': motivo_cierre,
                'observaciones': observaciones_cierre
            },
            request=request
        )

        mensaje_respuesta = (
            f"Turno cancelado por ausencia del paciente en Box {box.numero}. El box se encuentra disponible."
            if es_cancelado
            else f"Atención del Box {box.numero} finalizada."
        )

        ticket_data = TicketHistorialDetailSerializer(ticket_instancia).data if ticket_instancia else None
        notif = getattr(asignacion, '_notificacion_admision', None)
        cambios = getattr(asignacion, '_cambios_estudios', [])
        notif_data = NotificacionAdmisionSerializer(notif).data if notif else None

        if ticket_instancia:
            channel_layer = get_channel_layer()
            if channel_layer:
                cerrar_action = 'TICKET_CANCELLED' if es_cancelado else 'TICKET_FINISHED'
                cerrar_payload = {
                    'type': 'broadcast_event',
                    'payload': {
                        'event': 'TICKET_UPDATED',
                        'action': cerrar_action,
                        'data': {
                            'ticket_id': str(ticket_instancia.id_ticket),
                            'box_numero': box.numero,
                            'estado': ticket_instancia.estado,
                            'ticket': ticket_data,
                        }
                    }
                }
                async_to_sync(channel_layer.group_send)('sgtp_tickets_live', cerrar_payload)
                async_to_sync(channel_layer.group_send)('sgtp_queue_live', cerrar_payload)

            MonitorService.notificar_estado_box(ticket_instancia, box)
            PushService.eliminar_suscripciones_turno(ticket_instancia.num_totem)

            if channel_layer:

                if notif:
                    paciente = getattr(ticket_instancia, 'paciente', None)
                    actor_nombre = (
                        f"{request.user.apellidos}, {request.user.nombre}".strip(', ')
                        if getattr(request.user, 'apellidos', None) or getattr(request.user, 'nombre', None)
                        else getattr(request.user, 'email', '')
                    )
                    ws_data = {
                        'ticket_id': str(ticket_instancia.id_ticket),
                        'num_totem': ticket_instancia.num_totem,
                        'paciente_dni': str(paciente.dni) if paciente and paciente.dni is not None else '',
                        'paciente_nombre': str(paciente.nombre or '') if paciente else '',
                        'paciente_apellido': str(paciente.apellidos or '') if paciente else '',
                        'box_numero': box.numero,
                        'actor': actor_nombre,
                        'timestamp': notif.created_at.isoformat() if notif.created_at else timezone.now().isoformat(),
                        'cambios': cambios,
                        'notificacion': notif_data,
                    }
                    ws_payload = {
                        'type': 'broadcast_event',
                        'payload': {
                            'event': 'ESTUDIOS_MODIFICADOS',
                            'action': 'ESTUDIOS_MODIFICADOS',
                            'data': ws_data,
                            **ws_data,
                        }
                    }
                    ws_lab_payload = {
                        'type': 'broadcast_event',
                        'payload': {
                            'event': 'ESTUDIOS_MODIFICADOS',
                            'action': 'ESTUDIOS_MODIFICADOS',
                            'ticket_id': str(ticket_instancia.id_ticket),
                            'box_numero': box.numero,
                            'timestamp': ws_data['timestamp'],
                        }
                    }
                    async_to_sync(channel_layer.group_send)('sgtp_tickets_live', ws_payload)
                    async_to_sync(channel_layer.group_send)('sgtp_lab_live', ws_lab_payload)
                    async_to_sync(channel_layer.group_send)('sgtp_monitor_operativo', ws_payload)

        return Response(
            {
                "mensaje": mensaje_respuesta,
                "box": self.get_serializer(box).data,
                "asignacion": AsignacionesBoxSerializer(asignacion).data,
                "ticket": ticket_data,
                "notificacion": notif_data,
            },
            status=status.HTTP_200_OK
        )

    @action(detail=False, methods=['get'], url_path='estado-general')
    def estado_general(self, request: Request) -> Response:
        """
        Monitoreo en tiempo real de todos los boxes para pantallas de sala y supervisión.
        """
        boxes = Box.objects.all().select_related('personal_actual').order_by('numero')
        return Response(self.get_serializer(boxes, many=True).data, status=status.HTTP_200_OK)


class AsignacionesBoxViewSet(viewsets.ReadOnlyModelViewSet):
    """
    Historial inmutable de asignaciones y atenciones en Box.
    """
    queryset = AsignacionesBox.objects.all().select_related('box', 'personal', 'ticket').order_by('-fecha_hora_inicio')
    serializer_class = AsignacionesBoxSerializer
    permission_classes = [IsAuthenticated, IsJefaRole]


app_name = 'boxes_endpoints'

router = DefaultRouter()
router.register(r'asignaciones', AsignacionesBoxViewSet, basename='asignaciones')
router.register(r'', BoxViewSet, basename='boxes')

urlpatterns = [
    path('', include(router.urls)),
]

__all__ = [
    'BoxViewSet',
    'AsignacionesBoxViewSet',
    'router',
    'urlpatterns',
]
