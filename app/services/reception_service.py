"""
Servicio para la emisión, secuenciación atómica y gestión del ciclo de vida
de los turnos de recepción generados en el Tótem Kiosco y reservas manuales en Admisión.
"""
import hashlib
import logging
import math
import re
from datetime import date, datetime, time, timedelta
from typing import Any, Dict, List, Optional, Tuple

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.core.exceptions import ValidationError
from django.db import connection, models, transaction
from django.utils import timezone

from app.models.audit import AccionAuditoria, CategoriaAuditoria, ResultadoAuditoria
from app.models.patient import Paciente
from app.models.reception import (
    CategoriaTurnoRecepcion,
    EstadoTurnoRecepcion,
    ReservaNumeroManual,
    TurnoRecepcion,
)
from app.models.ticket import Ticket
from app.services.audit_service import AuditService, enmascarar_dni

logger = logging.getLogger('app.services.reception')

LABEL_MAP = {
    'Ext': 'Extracción',
    'G': 'Guardia',
    'Med': 'Médicos',
    'Csl': 'Consulta',
}

PREFIJO_CANONICO_MAP = {
    'ext': CategoriaTurnoRecepcion.EXTRACCION,
    'g': CategoriaTurnoRecepcion.GUARDIA,
    'med': CategoriaTurnoRecepcion.MEDICOS,
    'csl': CategoriaTurnoRecepcion.CONSULTA,
}


def notificar_websocket_recepcion(evento: str, action: str, data: Dict[str, Any]) -> None:
    """Envía actualizaciones en tiempo real a los canales de tickets y colas."""
    try:
        channel_layer = get_channel_layer()
        if not channel_layer:
            return

        payload = {
            'type': 'broadcast_event',
            'payload': {
                'event': evento,
                'action': action,
                'data': data
            }
        }
        # Notificar al canal de tickets (Admisión / Técnicos)
        async_to_sync(channel_layer.group_send)('sgtp_tickets_live', payload)
        # Notificar al canal de cola multibox
        async_to_sync(channel_layer.group_send)('sgtp_queue_live', payload)
        # Notificar al canal de reportes solo señal de recarga sin PHI/DNI
        async_to_sync(channel_layer.group_send)(
            'sgtp_reports_live',
            {
                'type': 'broadcast_event',
                'payload': {
                    'event': 'REFRESH_REPORTS',
                    'action': 'REFRESH_REPORTS',
                },
            },
        )
    except Exception as e:
        logger.warning(f"Error al emitir WebSocket de recepción: {e}")


class ReceptionService:
    @staticmethod
    def _rango_dia_local(hoy: Optional[date] = None) -> Tuple[datetime, datetime]:
        """Retorna el rango (inicio, fin) aware en zona horaria local (ART) para `hoy`."""
        fecha_ref = hoy or timezone.localdate()
        tz = timezone.get_current_timezone()
        inicio_hoy = timezone.make_aware(datetime.combine(fecha_ref, time.min), tz)
        fin_hoy = timezone.make_aware(datetime.combine(fecha_ref, time.max), tz)
        return inicio_hoy, fin_hoy

    @staticmethod
    def _normalizar_prefijo(prefijo: Any) -> str:
        """Normaliza y valida el prefijo de categoría contra CategoriaTurnoRecepcion."""
        prefijo_raw = str(prefijo or '').strip()
        prefijo_limpio = PREFIJO_CANONICO_MAP.get(prefijo_raw.lower(), prefijo_raw)
        opciones_validas = [choice.value for choice in CategoriaTurnoRecepcion]
        if prefijo_limpio not in opciones_validas:
            raise ValidationError({'prefijo': f'Categoría inválida. Opciones: {opciones_validas}'})
        return prefijo_limpio

    @staticmethod
    def _acquire_prefix_lock(hoy: date, prefijo: str) -> None:
        """
        Adquiere un advisory lock transaccional por (fecha ART, prefijo) en PostgreSQL
        para serializar secuencias de Tótem y reservas manuales concurrentes.
        Es un no-op seguro en SQLite durante los tests.
        """
        if connection.vendor == 'postgresql':
            lock_str = f"sgtp_prefix_seq:{hoy.isoformat()}:{prefijo}"
            lock_key = int.from_bytes(
                hashlib.sha256(lock_str.encode('utf-8')).digest()[:8],
                byteorder='big',
                signed=True,
            )
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_xact_lock(%s)", [lock_key])

    @staticmethod
    def _max_secuencia_del_dia(hoy: date, prefijo: str) -> int:
        """
        Calcula la máxima secuencia utilizada hoy (ART) para `prefijo` considerando:
        (a) TurnoRecepcion creados hoy con ese prefijo,
        (b) Tickets creados hoy cuyo num_totem matchea ^<prefijo>-(\\d+)$ (incluyendo cancelados),
        (c) Reservas manuales activas y vigentes de hoy.
        """
        inicio_hoy, fin_hoy = ReceptionService._rango_dia_local(hoy)
        ahora = timezone.now()

        max_turno = (
            TurnoRecepcion.objects.filter(
                created_at__range=(inicio_hoy, fin_hoy),
                prefijo=prefijo,
            ).aggregate(max_seq=models.Max('numero_secuencia'))['max_seq']
            or 0
        )

        patron = re.compile(rf'^{re.escape(prefijo)}-(\d+)$', re.IGNORECASE)
        max_ticket = 0
        for num_totem in Ticket.objects.filter(
            fecha_hora_admision__range=(inicio_hoy, fin_hoy)
        ).values_list('num_totem', flat=True):
            if not num_totem:
                continue
            match = patron.match(str(num_totem).strip())
            if match:
                val = int(match.group(1))
                if val > max_ticket:
                    max_ticket = val

        max_reserva = (
            ReservaNumeroManual.objects.filter(
                fecha=hoy,
                prefijo=prefijo,
                activa=True,
                expires_at__gt=ahora,
            ).aggregate(max_seq=models.Max('numero_secuencia'))['max_seq']
            or 0
        )

        return max(max_turno, max_ticket, max_reserva)

    @staticmethod
    def _obtener_datos_paciente_por_dni(dni_raw: Any) -> Tuple[str, Optional[int]]:
        """Obtiene (dni_enmascarado, paciente_id) del paciente empadronado sin exponer PHI."""
        dni_enmascarado = enmascarar_dni(dni_raw)
        paciente_id = None
        dni_str = "".join(filter(str.isdigit, str(dni_raw or '').strip()))
        if dni_str:
            try:
                paciente = Paciente.objects.filter(dni=int(dni_str), is_deleted=False).only('id_paciente').first()
                if paciente:
                    paciente_id = paciente.pk
            except (ValueError, TypeError):
                pass
        return dni_enmascarado, paciente_id

    @staticmethod
    @transaction.atomic
    def emitir_turno(dni: str, prefijo: str) -> TurnoRecepcion:
        """
        Emite un nuevo turno secuencial diario para el Tótem de forma atómica.
        Evita colisiones con tickets ya emitidos y reservas manuales vigentes mediante
        advisory lock transaccional y cálculo de secuencia máxima diaria.
        """
        dni_limpio = "".join(filter(str.isdigit, str(dni or '')))
        if len(dni_limpio) < 6 or len(dni_limpio) > 10:
            raise ValidationError({'dni': 'El DNI debe contener entre 6 y 10 dígitos numéricos.'})

        prefijo_limpio = ReceptionService._normalizar_prefijo(prefijo)
        hoy = timezone.localdate()

        ReceptionService._acquire_prefix_lock(hoy, prefijo_limpio)
        siguiente_secuencia = ReceptionService._max_secuencia_del_dia(hoy, prefijo_limpio) + 1
        numero_llamado = f"{prefijo_limpio}-{siguiente_secuencia:02d}"
        categoria_label = LABEL_MAP.get(prefijo_limpio, prefijo_limpio)

        turno = TurnoRecepcion.objects.create(
            dni=dni_limpio,
            prefijo=prefijo_limpio,
            numero_secuencia=siguiente_secuencia,
            numero_llamado=numero_llamado,
            categoria_label=categoria_label,
            estado=EstadoTurnoRecepcion.PENDIENTE
        )

        notificar_websocket_recepcion(
            'RECEPTION_UPDATED',
            'TURNO_CREATED',
            {
                'id': str(turno.id),
                'dni': turno.dni,
                'prefijo': turno.prefijo,
                'numero_llamado': turno.numero_llamado,
                'categoria_label': turno.categoria_label,
                'estado': turno.estado,
                'created_at': turno.created_at.isoformat()
            }
        )

        return turno

    @staticmethod
    @transaction.atomic
    def reservar_numero_manual(
        prefijo: str,
        numero: Any,
        reservation_token: str,
        usuario: Optional[Any] = None,
    ) -> ReservaNumeroManual:
        """
        Reserva temporalmente (15 min) un número de llamado manual en Admisión.
        Previene que el Tótem o un puesto concurrente de Admisión emitan el mismo número.
        """
        prefijo_norm = ReceptionService._normalizar_prefijo(prefijo)

        try:
            num_int = int(str(numero).strip())
        except (ValueError, TypeError):
            raise ValidationError({'numero': 'El número de llamado debe ser un entero positivo.'})

        if num_int < 1:
            raise ValidationError({'numero': 'El número de llamado debe ser mayor o igual a 1.'})

        token_limpio = str(reservation_token or '').strip()
        if not token_limpio:
            raise ValidationError({'reservation_token': 'El token de reserva es obligatorio.'})
        if len(token_limpio) > 64:
            token_limpio = token_limpio[:64]

        hoy = timezone.localdate()
        inicio_hoy, fin_hoy = ReceptionService._rango_dia_local(hoy)
        ahora = timezone.now()
        numero_llamado = f"{prefijo_norm}-{num_int:02d}"

        ReceptionService._acquire_prefix_lock(hoy, prefijo_norm)

        # Desactivar reservas expiradas y reservas previas activas de este mismo token
        ReservaNumeroManual.objects.filter(activa=True, expires_at__lte=ahora).update(activa=False)
        ReservaNumeroManual.objects.filter(reservation_token=token_limpio, activa=True).update(activa=False)

        # 1. Colisión con Tickets emitidos hoy (cualquier estado, incluyendo Cancelado)
        patron = re.compile(rf'^{re.escape(prefijo_norm)}-(\d+)$', re.IGNORECASE)
        en_ticket = False
        for nt in Ticket.objects.filter(
            fecha_hora_admision__range=(inicio_hoy, fin_hoy)
        ).values_list('num_totem', flat=True):
            if not nt:
                continue
            nt_clean = str(nt).strip()
            if nt_clean.lower() == numero_llamado.lower():
                en_ticket = True
                break
            m = patron.match(nt_clean)
            if m and int(m.group(1)) == num_int:
                en_ticket = True
                break

        # 2. Colisión con TurnoRecepcion emitido hoy (cualquier estado)
        en_turno = TurnoRecepcion.objects.filter(
            created_at__range=(inicio_hoy, fin_hoy)
        ).filter(
            models.Q(prefijo=prefijo_norm, numero_secuencia=num_int)
            | models.Q(numero_llamado__iexact=numero_llamado)
        ).exists()

        # 3. Colisión con ReservaNumeroManual activa de otro token
        en_otra_reserva = (
            ReservaNumeroManual.objects.filter(
                fecha=hoy,
                prefijo=prefijo_norm,
                numero_secuencia=num_int,
                activa=True,
                expires_at__gt=ahora,
            )
            .exclude(reservation_token=token_limpio)
            .exists()
        )

        if en_ticket or en_turno or en_otra_reserva:
            msg = (
                f'El número de llamado {numero_llamado} ya fue utilizado o reservado hoy. '
                'Ingrese otro número para evitar duplicar el ticket.'
            )
            err = ValidationError(
                {'numero_llamado': ValidationError(msg, code='call_number_in_use')},
                code='call_number_in_use',
            )
            err.code = 'call_number_in_use'
            raise err

        operador_val = usuario if (usuario and getattr(usuario, 'is_authenticated', False)) else None
        reserva = ReservaNumeroManual.objects.create(
            fecha=hoy,
            prefijo=prefijo_norm,
            numero_secuencia=num_int,
            numero_llamado=numero_llamado,
            reservation_token=token_limpio,
            operador=operador_val,
            activa=True,
            consumida=False,
            expires_at=ahora + timedelta(minutes=15),
        )

        notificar_websocket_recepcion(
            'RECEPTION_UPDATED',
            'MANUAL_NUMBER_RESERVED',
            {
                'id': str(reserva.id),
                'prefijo': reserva.prefijo,
                'numero_secuencia': reserva.numero_secuencia,
                'numero_llamado': reserva.numero_llamado,
                'reservation_token': reserva.reservation_token,
                'expires_at': reserva.expires_at.isoformat(),
            }
        )

        return reserva

    @staticmethod
    @transaction.atomic
    def liberar_reserva_manual(reservation_token: Optional[str]) -> int:
        """Libera cualquier reserva manual activa asociada al reservation_token dado."""
        token_limpio = str(reservation_token or '').strip()
        if not token_limpio:
            return 0
        released_count = ReservaNumeroManual.objects.filter(
            reservation_token=token_limpio,
            activa=True,
        ).update(activa=False)
        return released_count

    @staticmethod
    @transaction.atomic
    def consumir_reserva_manual(
        numero_llamado: Optional[str],
        reservation_token: Optional[str] = None,
    ) -> int:
        """Marca como consumida e inactiva la reserva manual asociada al ticket recién emitido."""
        hoy = timezone.localdate()
        clean_num = str(numero_llamado or '').strip()
        match = re.match(r'^(Ext|G|Med|Csl)[-\s]?(\d+)$', clean_num, re.IGNORECASE)
        if match:
            prefijo_raw, num_str = match.groups()
            prefijo_norm = PREFIJO_CANONICO_MAP.get(prefijo_raw.lower(), prefijo_raw)
            clean_num = f"{prefijo_norm}-{int(num_str):02d}"

        token_limpio = str(reservation_token or '').strip()
        cond = models.Q()
        if token_limpio:
            cond |= models.Q(reservation_token=token_limpio)
        if clean_num:
            cond |= models.Q(numero_llamado__iexact=clean_num)

        if not cond:
            return 0

        return ReservaNumeroManual.objects.filter(
            fecha=hoy,
            activa=True,
        ).filter(cond).update(activa=False, consumida=True)

    @staticmethod
    def obtener_turnos_pendientes_hoy() -> List[TurnoRecepcion]:
        """
        Retorna únicamente los turnos del día que siguen en espera activa,
        ordenados según prioridad asistencial de Triage (Guardia > Médicos > Extracción > Consulta)
        y criterio cronológico FIFO (created_at).
        """
        inicio_hoy, _ = ReceptionService._rango_dia_local()

        orden_prioridad = models.Case(
            models.When(prefijo='G', then=models.Value(1)),
            models.When(prefijo='Med', then=models.Value(2)),
            models.When(prefijo='Ext', then=models.Value(3)),
            models.When(prefijo='Csl', then=models.Value(4)),
            default=models.Value(99),
            output_field=models.IntegerField()
        )

        return TurnoRecepcion.objects.filter(
            created_at__gte=inicio_hoy,
            estado=EstadoTurnoRecepcion.PENDIENTE
        ).annotate(
            prioridad_triage=orden_prioridad
        ).order_by('prioridad_triage', 'created_at')

    @staticmethod
    def obtener_turnos_en_atencion_hoy() -> List[TurnoRecepcion]:
        """
        Retorna los turnos del día que se encuentran en estado 'En Atencion',
        ordenados del más recientemente actualizado al más antiguo.
        """
        inicio_hoy, _ = ReceptionService._rango_dia_local()

        return TurnoRecepcion.objects.filter(
            created_at__gte=inicio_hoy,
            estado=EstadoTurnoRecepcion.EN_ATENCION
        ).order_by('-updated_at')

    @staticmethod
    @transaction.atomic
    def llamar_turno(
        turno_id: str,
        usuario: Optional[Any] = None,
        request: Optional[Any] = None
    ) -> TurnoRecepcion:
        """Marca un turno como 'En Atención' cuando la recepcionista lo convoca."""
        from app.services.monitor_service import MonitorService

        turno = TurnoRecepcion.objects.select_for_update().get(id=turno_id)
        if turno.estado != EstadoTurnoRecepcion.PENDIENTE:
            raise ValidationError({'estado': f'El turno ya no está pendiente (estado: {turno.estado}).'})

        ahora = timezone.now()
        turno.estado = EstadoTurnoRecepcion.EN_ATENCION
        turno.intentos_llamado = 1
        turno.ultimo_llamado_at = ahora
        turno.save(update_fields=['estado', 'intentos_llamado', 'ultimo_llamado_at', 'updated_at'])

        notificar_websocket_recepcion(
            'RECEPTION_UPDATED',
            'TURNO_CALLED',
            {
                'id': str(turno.id),
                'numero_llamado': turno.numero_llamado,
                'dni': turno.dni,
                'estado': turno.estado,
                'intentos_llamado': turno.intentos_llamado,
                'ultimo_llamado_at': turno.ultimo_llamado_at.isoformat(),
            }
        )
        MonitorService.notificar_llamado_admision(turno)

        try:
            dni_enmascarado, paciente_id = ReceptionService._obtener_datos_paciente_por_dni(turno.dni)
            usuario_audit = usuario if (usuario and getattr(usuario, 'is_authenticated', False)) else None
            AuditService.registrar_evento(
                accion=AccionAuditoria.PACIENTE_LLAMADO,
                categoria=CategoriaAuditoria.ADMISION,
                usuario=usuario_audit,
                resultado=ResultadoAuditoria.EXITO,
                request=request,
                descripcion=(
                    f"Llamado en Admisión — Turno {turno.numero_llamado} · DNI: {dni_enmascarado}"
                )[:255],
                entidad_tipo='TurnoRecepcion',
                entidad_id=str(turno.id),
                metadata={
                    'sector': 'admision',
                    'num_totem': turno.numero_llamado,
                    'turno': turno.numero_llamado,
                    'ticket': turno.numero_llamado,
                    'dni_enmascarado': dni_enmascarado,
                    'paciente_id': paciente_id,
                    'intentos_llamado': turno.intentos_llamado,
                }
            )
        except Exception as audit_err:
            logger.warning(f"Error registrando auditoría en llamar_turno: {audit_err}")

        return turno

    @staticmethod
    @transaction.atomic
    def rellamar_turno(
        turno_id: str,
        usuario: Optional[Any] = None,
        request: Optional[Any] = None
    ) -> TurnoRecepcion:
        """
        Vuelve a convocar en monitor/voz a un turno que ya está 'En Atención'.
        Permite hasta 3 llamados totales con un cooldown mínimo de 5 segundos.
        """
        from app.services.monitor_service import MonitorService

        turno = TurnoRecepcion.objects.select_for_update().get(id=turno_id)
        if turno.estado != EstadoTurnoRecepcion.EN_ATENCION:
            err = ValidationError(
                {'estado': f'El turno debe estar En Atención para volver a llamarlo (estado: {turno.estado}).'},
                code='invalid_state',
            )
            err.code = 'invalid_state'
            raise err

        if int(turno.intentos_llamado or 0) >= MonitorService.MAX_INTENTOS_LLAMADO:
            err = ValidationError(
                {'intentos_llamado': 'Se alcanzó el máximo de 3 llamados para este turno. Puede cancelarlo como ausente.'},
                code='max_recalls_reached',
            )
            err.code = 'max_recalls_reached'
            raise err

        ahora = timezone.now()
        if turno.ultimo_llamado_at:
            elapsed = (ahora - turno.ultimo_llamado_at).total_seconds()
            if elapsed < MonitorService.COOLDOWN_RELLAMADO_SEGUNDOS:
                retry_after = max(1, math.ceil(MonitorService.COOLDOWN_RELLAMADO_SEGUNDOS - elapsed))
                err = ValidationError(
                    {'detail': f'Espere {retry_after}s antes de volver a llamar.'},
                    code='cooldown_active',
                )
                err.code = 'cooldown_active'
                err.retry_after = retry_after
                raise err

        turno.intentos_llamado = max(1, int(turno.intentos_llamado or 0)) + 1
        turno.ultimo_llamado_at = ahora
        turno.save(update_fields=['intentos_llamado', 'ultimo_llamado_at', 'updated_at'])

        notificar_websocket_recepcion(
            'RECEPTION_UPDATED',
            'TURNO_RECALLED',
            {
                'id': str(turno.id),
                'numero_llamado': turno.numero_llamado,
                'dni': turno.dni,
                'estado': turno.estado,
                'intentos_llamado': turno.intentos_llamado,
                'ultimo_llamado_at': turno.ultimo_llamado_at.isoformat(),
            }
        )
        MonitorService.notificar_llamado_admision(turno)

        try:
            dni_enmascarado, paciente_id = ReceptionService._obtener_datos_paciente_por_dni(turno.dni)
            usuario_audit = usuario if (usuario and getattr(usuario, 'is_authenticated', False)) else None
            AuditService.registrar_evento(
                accion=AccionAuditoria.TURNO_RELLAMADO,
                categoria=CategoriaAuditoria.ADMISION,
                usuario=usuario_audit,
                resultado=ResultadoAuditoria.EXITO,
                request=request,
                descripcion=(
                    f"Rellamado ({turno.intentos_llamado}/{MonitorService.MAX_INTENTOS_LLAMADO}) en Admisión — "
                    f"Turno {turno.numero_llamado} · DNI: {dni_enmascarado}"
                )[:255],
                entidad_tipo='TurnoRecepcion',
                entidad_id=str(turno.id),
                metadata={
                    'sector': 'admision',
                    'num_totem': turno.numero_llamado,
                    'turno': turno.numero_llamado,
                    'ticket': turno.numero_llamado,
                    'dni_enmascarado': dni_enmascarado,
                    'paciente_id': paciente_id,
                    'intentos_llamado': turno.intentos_llamado,
                }
            )
        except Exception as audit_err:
            logger.warning(f"Error registrando auditoría en rellamar_turno: {audit_err}")

        return turno

    @staticmethod
    @transaction.atomic
    def cancelar_turno(
        turno_id: str,
        motivo: Optional[str] = None,
        usuario: Optional[Any] = None,
        request: Optional[Any] = None
    ) -> TurnoRecepcion:
        """Cancela un turno de recepción (ej. por ausencia del paciente en sala)."""
        from app.services.monitor_service import MonitorService

        turno = TurnoRecepcion.objects.select_for_update().get(id=turno_id)
        if turno.estado in [EstadoTurnoRecepcion.FINALIZADO, EstadoTurnoRecepcion.CANCELADO]:
            raise ValidationError({'estado': f'No se puede cancelar un turno ya {turno.estado.lower()}.'})

        turno.estado = EstadoTurnoRecepcion.CANCELADO
        turno.motivo_cancelacion = (motivo or 'Paciente ausente / No respondió al llamado').strip()
        turno.save(update_fields=['estado', 'motivo_cancelacion', 'updated_at'])

        notificar_websocket_recepcion(
            'RECEPTION_UPDATED',
            'TURNO_CANCELLED',
            {
                'id': str(turno.id),
                'numero_llamado': turno.numero_llamado,
                'dni': turno.dni,
                'estado': turno.estado,
                'motivo_cancelacion': turno.motivo_cancelacion
            }
        )
        MonitorService.notificar_estado_admision(turno)

        try:
            dni_enmascarado, paciente_id = ReceptionService._obtener_datos_paciente_por_dni(turno.dni)
            usuario_audit = usuario if (usuario and getattr(usuario, 'is_authenticated', False)) else None
            AuditService.registrar_evento(
                usuario=usuario_audit,
                request=request,
                accion=AccionAuditoria.ATENCION_CANCELADA,
                categoria=CategoriaAuditoria.ADMISION,
                resultado=ResultadoAuditoria.EXITO,
                descripcion=(
                    f"Cancelación en Admisión — Turno {turno.numero_llamado} "
                    f"· DNI: {dni_enmascarado} ({turno.motivo_cancelacion})"
                )[:255],
                entidad_tipo='TurnoRecepcion',
                entidad_id=str(turno.id),
                metadata={
                    'motivo': turno.motivo_cancelacion,
                    'sector': 'admision',
                    'num_totem': turno.numero_llamado,
                    'turno': turno.numero_llamado,
                    'ticket': turno.numero_llamado,
                    'dni_enmascarado': dni_enmascarado,
                    'paciente_id': paciente_id,
                }
            )
        except Exception as audit_err:
            logger.warning(f"Error registrando auditoría en cancelar_turno: {audit_err}")

        return turno

    @staticmethod
    @transaction.atomic
    def finalizar_turno(
        turno_id: str,
        usuario: Optional[Any] = None,
        request: Optional[Any] = None,
    ) -> TurnoRecepcion:
        """Marca un turno de recepción como finalizado por su UUID validando estado previo y registrando auditoría."""
        from app.services.monitor_service import MonitorService

        turno = TurnoRecepcion.objects.select_for_update().get(id=turno_id)
        if turno.estado in [EstadoTurnoRecepcion.FINALIZADO, EstadoTurnoRecepcion.CANCELADO]:
            raise ValidationError({'estado': f'No se puede finalizar un turno ya {turno.estado.lower()}.'})

        turno.estado = EstadoTurnoRecepcion.FINALIZADO
        turno.save(update_fields=['estado', 'updated_at'])

        notificar_websocket_recepcion(
            'RECEPTION_UPDATED',
            'TURNO_FINALIZED',
            {
                'id': str(turno.id),
                'numero_llamado': turno.numero_llamado,
                'dni': turno.dni,
                'estado': turno.estado
            }
        )
        MonitorService.notificar_estado_admision(turno)

        try:
            dni_enmascarado, paciente_id = ReceptionService._obtener_datos_paciente_por_dni(turno.dni)
            usuario_audit = usuario if (usuario and getattr(usuario, 'is_authenticated', False)) else None
            AuditService.registrar_evento(
                accion=AccionAuditoria.ATENCION_FINALIZADA,
                categoria=CategoriaAuditoria.ADMISION,
                usuario=usuario_audit,
                resultado=ResultadoAuditoria.EXITO,
                request=request,
                descripcion=f"Finalización de turno en Admisión — Turno {turno.numero_llamado} · DNI: {dni_enmascarado}"[:255],
                entidad_tipo='TurnoRecepcion',
                entidad_id=str(turno.id),
                metadata={
                    'sector': 'admision',
                    'num_totem': turno.numero_llamado,
                    'turno': turno.numero_llamado,
                    'dni_enmascarado': dni_enmascarado,
                    'paciente_id': paciente_id,
                },
            )
        except Exception as audit_err:
            logger.warning(f"Error registrando auditoría en finalizar_turno: {audit_err}")

        return turno

    @staticmethod
    @transaction.atomic
    def finalizar_por_numero(numero_llamado: Optional[str] = None, dni: Optional[Any] = None) -> List[TurnoRecepcion]:
        """
        Marca el turno como finalizado cuando se emite el ticket asistencial en admisión.
        Busca de forma tolerante por número de llamado (insensible a mayúsculas/minúsculas)
        o por el DNI del paciente admitido.
        """
        inicio_hoy, _ = ReceptionService._rango_dia_local()

        condiciones = models.Q()
        if numero_llamado and str(numero_llamado).strip():
            clean_num = str(numero_llamado).strip()
            condiciones |= models.Q(numero_llamado__iexact=clean_num)

            match = re.match(r'^([a-zA-Z]+)[-\s]?(\d+)$', clean_num)
            if match:
                pref, num = match.groups()
                condiciones |= models.Q(prefijo__iexact=pref, numero_secuencia=int(num))

        if dni:
            clean_dni = "".join(filter(str.isdigit, str(dni)))
            if clean_dni:
                condiciones |= models.Q(dni=clean_dni)

        if not condiciones:
            return []

        turnos = TurnoRecepcion.objects.select_for_update().filter(
            models.Q(created_at__gte=inicio_hoy) &
            models.Q(estado__in=[EstadoTurnoRecepcion.PENDIENTE, EstadoTurnoRecepcion.EN_ATENCION]) &
            condiciones
        )

        finalizados = []
        from app.services.monitor_service import MonitorService
        for turno in turnos:
            turno.estado = EstadoTurnoRecepcion.FINALIZADO
            turno.save(update_fields=['estado', 'updated_at'])
            finalizados.append(turno)

            notificar_websocket_recepcion(
                'RECEPTION_UPDATED',
                'TURNO_FINALIZED',
                {
                    'id': str(turno.id),
                    'numero_llamado': turno.numero_llamado,
                    'dni': turno.dni,
                    'estado': turno.estado
                }
            )
            MonitorService.notificar_estado_admision(turno)

        return finalizados
