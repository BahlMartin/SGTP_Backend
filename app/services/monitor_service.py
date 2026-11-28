"""
Servicio centralizado para Monitores de Sala de Espera (Admisión y Box),
seguridad por clave/bloqueo del Monitor Box, estado QR Mi Turno (ZERO PHI)
y difusión sanitizada por WebSockets y Web Push.
"""
from datetime import datetime, time
import logging
import re
from typing import Any, Dict, List, Optional, Tuple

from django.conf import settings
from django.contrib.auth.hashers import check_password, make_password
from django.core.exceptions import ValidationError
from django.core.signing import BadSignature, SignatureExpired, TimestampSigner
from django.db import transaction
from django.utils import timezone

from app.core.audit_context import resolver_ip_cliente
from app.models.audit import AccionAuditoria, CategoriaAuditoria, ResultadoAuditoria
from app.models.monitor import ConfiguracionMonitores, FormatoNombreBox
from app.models.reception import EstadoTurnoRecepcion, TurnoRecepcion
from app.models.ticket import EstadoTicket, Ticket
from app.services.audit_service import AuditService
from app.services.push_service import PushService
from app.services.tts_service import TTSService
from app.services.websocket_notifier import emitir_evento_ws

logger = logging.getLogger('app.services.monitor')

PREFIJO_CANONICO_MAP = {
    'ext': 'Ext',
    'g': 'G',
    'med': 'Med',
    'csl': 'Csl',
}


class MonitorService:
    """
    Orquestador de snapshots, seguridad, formateo de nombres sin exposición
    indebida de PHI y eventos en tiempo real de Monitores de Sala.
    """

    MAX_INTENTOS_LLAMADO = 3
    COOLDOWN_RELLAMADO_SEGUNDOS = 5
    MAX_INTENTOS_CLAVE_BOX = 3
    HISTORIAL_MONITOR_LIMIT = 8
    TOKEN_SALT = 'sgtp.monitor_box.access'
    TOKEN_MAX_AGE_SECONDS = 60 * 60 * 24 * 30  # 30 días (revocado al cambiar token_version)

    @classmethod
    def _rango_dia_local(cls) -> Tuple[datetime, datetime]:
        from app.services.reception_service import ReceptionService
        return ReceptionService._rango_dia_local()

    @classmethod
    def normalizar_numero_llamado(cls, raw: Any) -> str:
        clean = str(raw or '').strip()
        if not clean:
            return ''
        match = re.match(r'^(Ext|G|Med|Csl)[-\s]*(\d+)$', clean, re.IGNORECASE)
        if match:
            pref_raw, num_raw = match.groups()
            pref = PREFIJO_CANONICO_MAP.get(pref_raw.lower(), pref_raw)
            return f"{pref}-{int(num_raw):02d}"
        return clean

    @classmethod
    def formatear_nombre_paciente(cls, paciente: Any, formato: Optional[str] = None) -> str:
        if not paciente:
            return ''
        nombre = str(getattr(paciente, 'nombre', '') or '').strip()
        apellidos = str(getattr(paciente, 'apellidos', '') or '').strip()

        if formato is None:
            formato = ConfiguracionMonitores.get_solo().formato_nombre_box

        if formato == FormatoNombreBox.SOLO_NOMBRE:
            return nombre or apellidos
        if formato == FormatoNombreBox.NOMBRE_INICIAL:
            if nombre and apellidos:
                return f"{nombre} {apellidos[0].upper()}."
            return nombre or apellidos
        return f"{nombre} {apellidos}".strip()

    @classmethod
    def resolver_box_numero(cls, ticket: Ticket) -> Optional[int]:
        if getattr(ticket, 'box_actual', None) is not None:
            return ticket.box_actual.numero

        cache = getattr(ticket, '_prefetched_objects_cache', {})
        if 'asignaciones_historial' in cache:
            asigs = list(ticket.asignaciones_historial.all())
            if asigs:
                asigs.sort(key=lambda a: a.fecha_hora_inicio, reverse=True)
                if asigs[0].box is not None:
                    return asigs[0].box.numero
            return None

        ultima_asig = (
            ticket.asignaciones_historial.select_related('box')
            .order_by('-fecha_hora_inicio')
            .first()
        )
        if ultima_asig and ultima_asig.box is not None:
            return ultima_asig.box.numero
        return None

    @classmethod
    def _serializar_turno_admision_publico(cls, turno: TurnoRecepcion) -> Dict[str, Any]:
        """Serializa un TurnoRecepcion estrictamente SIN PHI."""
        return {
            'id': str(turno.id),
            'numero_llamado': turno.numero_llamado,
            'categoria_label': turno.categoria_label,
            'estado': turno.estado,
            'intentos_llamado': turno.intentos_llamado,
            'ultimo_llamado_at': turno.ultimo_llamado_at.isoformat() if turno.ultimo_llamado_at else None,
            'destino': 'admision',
        }

    @classmethod
    def _serializar_ticket_box(
        cls,
        ticket: Ticket,
        incluir_paciente_display: bool = False,
        formato_nombre: Optional[str] = None,
        box_numero_override: Optional[int] = None,
    ) -> Dict[str, Any]:
        box_num = box_numero_override if box_numero_override is not None else cls.resolver_box_numero(ticket)
        data: Dict[str, Any] = {
            'id': str(ticket.id_ticket),
            'ticket_id': str(ticket.id_ticket),
            'numero_llamado': ticket.num_totem,
            'box_numero': box_num,
            'estado': ticket.estado,
            'intentos_llamado': ticket.intentos_llamado,
            'ultimo_llamado_at': ticket.ultimo_llamado_at.isoformat() if ticket.ultimo_llamado_at else None,
            'destino': 'box',
        }
        if incluir_paciente_display:
            data['paciente_display'] = cls.formatear_nombre_paciente(
                getattr(ticket, 'paciente', None),
                formato=formato_nombre,
            )
        return data

    @classmethod
    def _obtener_admision_snapshot_data(cls) -> Dict[str, Any]:
        inicio_hoy, fin_hoy = cls._rango_dia_local()
        llamados_qs = (
            TurnoRecepcion.objects.filter(
                created_at__range=(inicio_hoy, fin_hoy),
                ultimo_llamado_at__isnull=False,
            )
            .order_by('-ultimo_llamado_at', '-updated_at')
        )
        historial_list = list(llamados_qs[: cls.HISTORIAL_MONITOR_LIMIT])
        llamado_actual = next(
            (t for t in historial_list if t.estado == EstadoTurnoRecepcion.EN_ATENCION),
            None,
        )
        if llamado_actual is None:
            llamado_actual = llamados_qs.filter(estado=EstadoTurnoRecepcion.EN_ATENCION).first()

        return {
            'llamado_actual': cls._serializar_turno_admision_publico(llamado_actual) if llamado_actual else None,
            'historial': [cls._serializar_turno_admision_publico(t) for t in historial_list],
        }

    @classmethod
    def _obtener_boxes_snapshot_data(
        cls,
        incluir_paciente_display: bool = False,
        formato_nombre: Optional[str] = None,
    ) -> Dict[str, Any]:
        inicio_hoy, fin_hoy = cls._rango_dia_local()
        base_qs = (
            Ticket.objects.filter(
                fecha_hora_admision__range=(inicio_hoy, fin_hoy),
                is_deleted=False,
                ultimo_llamado_at__isnull=False,
            )
            .select_related('box_actual', 'paciente')
            .prefetch_related('asignaciones_historial__box')
            .order_by('-ultimo_llamado_at', '-fecha_hora_admision')
        )
        historial_list = list(base_qs[: cls.HISTORIAL_MONITOR_LIMIT])
        activos_list = [t for t in historial_list if t.estado == EstadoTicket.EN_ATENCION]
        if not activos_list:
            activos_list = list(base_qs.filter(estado=EstadoTicket.EN_ATENCION)[: cls.HISTORIAL_MONITOR_LIMIT])

        llamado_actual = activos_list[0] if activos_list else None

        return {
            'llamado_actual': (
                cls._serializar_ticket_box(
                    llamado_actual,
                    incluir_paciente_display=incluir_paciente_display,
                    formato_nombre=formato_nombre,
                )
                if llamado_actual
                else None
            ),
            'llamados_activos': [
                cls._serializar_ticket_box(
                    t,
                    incluir_paciente_display=incluir_paciente_display,
                    formato_nombre=formato_nombre,
                )
                for t in activos_list
            ],
            'historial': [
                cls._serializar_ticket_box(
                    t,
                    incluir_paciente_display=incluir_paciente_display,
                    formato_nombre=formato_nombre,
                )
                for t in historial_list
            ],
        }

    @classmethod
    def obtener_snapshot_publico(cls) -> Dict[str, Any]:
        config = ConfiguracionMonitores.get_solo()
        return {
            'admision': cls._obtener_admision_snapshot_data(),
            'boxes': cls._obtener_boxes_snapshot_data(incluir_paciente_display=False),
            'config': {
                'voz_admision': config.voz_admision,
                'voz_box': config.voz_box,
                'velocidad_voz': config.velocidad_voz,
            },
            'vapid_public_key': str(getattr(settings, 'VAPID_PUBLIC_KEY', '') or '').strip(),
            'server_time': timezone.now().isoformat(),
        }

    @classmethod
    def obtener_snapshot_box(cls) -> Dict[str, Any]:
        config = ConfiguracionMonitores.get_solo()
        boxes_data = cls._obtener_boxes_snapshot_data(
            incluir_paciente_display=True,
            formato_nombre=config.formato_nombre_box,
        )
        return {
            **boxes_data,
            'config': {
                'formato_nombre_box': config.formato_nombre_box,
                'voz_admision': config.voz_admision,
                'voz_box': config.voz_box,
                'velocidad_voz': config.velocidad_voz,
            },
            'vapid_public_key': str(getattr(settings, 'VAPID_PUBLIC_KEY', '') or '').strip(),
            'server_time': timezone.now().isoformat(),
        }

    @classmethod
    def obtener_estado_mi_turno(cls, raw_numero: Any) -> Dict[str, Any]:
        """
        Retorna el estado actual del turno consultado vía QR móvil.
        Estrictamente ZERO PHI.
        """
        numero_norm = cls.normalizar_numero_llamado(raw_numero)
        if not numero_norm:
            raise ValidationError({'turno': 'Debe ingresar un número de turno válido.'})

        inicio_hoy, fin_hoy = cls._rango_dia_local()

        ticket = (
            Ticket.objects.filter(
                fecha_hora_admision__range=(inicio_hoy, fin_hoy),
                is_deleted=False,
                num_totem__iexact=numero_norm,
            )
            .select_related('box_actual')
            .prefetch_related('asignaciones_historial__box')
            .order_by('-fecha_hora_admision')
            .first()
        )

        if ticket:
            box_numero = cls.resolver_box_numero(ticket)
            etapa_map = {
                EstadoTicket.PENDIENTE: 'esperando_box',
                EstadoTicket.EN_ATENCION: 'llamado_box',
                EstadoTicket.FINALIZADO: 'finalizado',
                EstadoTicket.CANCELADO: 'cancelado',
            }
            return {
                'encontrado': True,
                'numero_llamado': ticket.num_totem,
                'etapa': etapa_map.get(ticket.estado, 'esperando_box'),
                'destino': 'box',
                'box_numero': box_numero,
                'estado': ticket.estado,
                'intentos_llamado': ticket.intentos_llamado,
                'ultimo_llamado_at': ticket.ultimo_llamado_at.isoformat() if ticket.ultimo_llamado_at else None,
                'server_time': timezone.now().isoformat(),
            }

        turno = (
            TurnoRecepcion.objects.filter(
                created_at__range=(inicio_hoy, fin_hoy),
                numero_llamado__iexact=numero_norm,
            )
            .order_by('-created_at')
            .first()
        )

        if turno:
            etapa_map = {
                EstadoTurnoRecepcion.PENDIENTE: 'esperando_admision',
                EstadoTurnoRecepcion.EN_ATENCION: 'llamado_admision',
                EstadoTurnoRecepcion.FINALIZADO: 'esperando_box',
                EstadoTurnoRecepcion.CANCELADO: 'cancelado',
            }
            return {
                'encontrado': True,
                'numero_llamado': turno.numero_llamado,
                'etapa': etapa_map.get(turno.estado, 'esperando_admision'),
                'destino': 'admision' if turno.estado != EstadoTurnoRecepcion.FINALIZADO else 'box',
                'box_numero': None,
                'estado': turno.estado,
                'intentos_llamado': turno.intentos_llamado,
                'ultimo_llamado_at': turno.ultimo_llamado_at.isoformat() if turno.ultimo_llamado_at else None,
                'server_time': timezone.now().isoformat(),
            }

        return {
            'encontrado': False,
            'numero_llamado': numero_norm,
            'etapa': 'no_encontrado',
            'destino': None,
            'box_numero': None,
            'estado': None,
            'intentos_llamado': 0,
            'ultimo_llamado_at': None,
            'server_time': timezone.now().isoformat(),
        }

    # ==========================================================================
    # SEGURIDAD DE MONITOR BOX (PASSCODE, LOCKOUT, TOKEN VERSIONADO)
    # ==========================================================================

    @classmethod
    def obtener_estado_acceso_box(cls) -> Dict[str, Any]:
        config = ConfiguracionMonitores.get_solo()
        return {
            'bloqueado': config.monitor_box_bloqueado,
            'clave_configurada': bool(config.clave_box_hash),
            'intentos_fallidos': config.intentos_fallidos_box,
            'intentos_fallidos_box': config.intentos_fallidos_box,
            'max_intentos': cls.MAX_INTENTOS_CLAVE_BOX,
            'intentos_restantes': max(0, cls.MAX_INTENTOS_CLAVE_BOX - config.intentos_fallidos_box),
            'bloqueado_en': config.bloqueado_en.isoformat() if config.bloqueado_en else None,
        }

    @classmethod
    def generar_token_monitor_box(cls, token_version: int) -> str:
        signer = TimestampSigner(salt=cls.TOKEN_SALT)
        return signer.sign_object({'scope': 'monitor_box', 'v': int(token_version)})

    @classmethod
    def validar_token_monitor_box(cls, token: Optional[str]) -> bool:
        token_str = str(token or '').strip()
        if not token_str:
            return False
        signer = TimestampSigner(salt=cls.TOKEN_SALT)
        try:
            payload = signer.unsign_object(token_str, max_age=cls.TOKEN_MAX_AGE_SECONDS)
        except (BadSignature, SignatureExpired):
            return False

        if not isinstance(payload, dict) or payload.get('scope') != 'monitor_box':
            return False

        config = ConfiguracionMonitores.get_solo()
        if config.monitor_box_bloqueado or not config.clave_box_hash:
            return False
        return payload.get('v') == config.token_version

    @classmethod
    @transaction.atomic
    def verificar_clave_box(cls, clave: str, request: Optional[Any] = None) -> Tuple[int, Dict[str, Any]]:
        """
        Verifica la clave de desbloqueo del Monitor de Box.
        Retorna (http_status, payload_dict):
        - 400 si no hay clave configurada.
        - 423 si está bloqueado (o acaba de bloquearse al 3er fallo).
        - 401 en intento fallido 1 o 2.
        - 200 con token firmado TimestampSigner en éxito.
        """
        config = ConfiguracionMonitores.get_solo(for_update=True)

        if not config.clave_box_hash:
            return 400, {
                'error': 'NO_PASSCODE_CONFIGURED',
                'detail': 'No hay clave configurada para el Monitor de Box. Solicite a Jefatura definir una.',
                'bloqueado': config.monitor_box_bloqueado,
            }

        if config.monitor_box_bloqueado:
            return 423, {
                'error': 'MONITOR_BOX_LOCKED',
                'detail': 'Monitor de Box bloqueado por múltiples intentos fallidos. Solicite restitución a Jefatura.',
                'bloqueado': True,
                'intentos_fallidos': config.intentos_fallidos_box,
                'intentos_restantes': 0,
                'max_intentos': cls.MAX_INTENTOS_CLAVE_BOX,
                'bloqueado_en': config.bloqueado_en.isoformat() if config.bloqueado_en else None,
            }

        clave_str = str(clave or '')
        if check_password(clave_str, config.clave_box_hash):
            config.intentos_fallidos_box = 0
            config.save(update_fields=['intentos_fallidos_box', 'updated_at'])
            token = cls.generar_token_monitor_box(config.token_version)
            return 200, {
                'ok': True,
                'token': token,
                'token_version': config.token_version,
                'bloqueado': False,
            }

        # Intento fallido
        ip_cliente = resolver_ip_cliente(request)[0] if request else '127.0.0.1'
        config.intentos_fallidos_box += 1
        config.ultima_ip_fallo = ip_cliente

        if config.intentos_fallidos_box >= cls.MAX_INTENTOS_CLAVE_BOX:
            config.monitor_box_bloqueado = True
            config.bloqueado_en = timezone.now()
            config.save(update_fields=[
                'intentos_fallidos_box',
                'ultima_ip_fallo',
                'monitor_box_bloqueado',
                'bloqueado_en',
                'updated_at',
            ])
            try:
                AuditService.registrar_evento(
                    accion=AccionAuditoria.MONITOR_BOX_BLOQUEADO,
                    categoria=CategoriaAuditoria.GESTION,
                    usuario=None,
                    resultado=ResultadoAuditoria.DENEGADO,
                    descripcion=(
                        f"Monitor de Box bloqueado automáticamente tras {config.intentos_fallidos_box} "
                        f"intentos fallidos desde IP {ip_cliente}"
                    )[:255],
                    entidad_tipo='ConfiguracionMonitores',
                    entidad_id='1',
                    metadata={
                        'intentos_fallidos': config.intentos_fallidos_box,
                        'ip': ip_cliente,
                    },
                    request=request,
                )
            except Exception as err:
                logger.warning(f"Error auditando MONITOR_BOX_BLOQUEADO: {err}")

            emitir_evento_ws(
                'sgtp_monitor_operativo',
                'MONITOR_BOX_BLOQUEADO',
                {
                    'bloqueado': True,
                    'intentos_fallidos_box': config.intentos_fallidos_box,
                    'bloqueado_en': config.bloqueado_en.isoformat() if config.bloqueado_en else None,
                    'ultima_ip_fallo': config.ultima_ip_fallo,
                },
            )

            return 423, {
                'error': 'MONITOR_BOX_LOCKED',
                'detail': 'Monitor de Box bloqueado tras 3 intentos fallidos. Solicite restitución a Jefatura.',
                'bloqueado': True,
                'intentos_fallidos': config.intentos_fallidos_box,
                'intentos_restantes': 0,
                'max_intentos': cls.MAX_INTENTOS_CLAVE_BOX,
                'bloqueado_en': config.bloqueado_en.isoformat() if config.bloqueado_en else None,
            }

        config.save(update_fields=['intentos_fallidos_box', 'ultima_ip_fallo', 'updated_at'])
        try:
            AuditService.registrar_evento(
                accion=AccionAuditoria.MONITOR_BOX_ACCESO_FALLIDO,
                categoria=CategoriaAuditoria.ACCESO,
                usuario=None,
                resultado=ResultadoAuditoria.FALLO,
                descripcion=(
                    f"Intento fallido ({config.intentos_fallidos_box}/{cls.MAX_INTENTOS_CLAVE_BOX}) "
                    f"de desbloqueo del Monitor de Box desde IP {ip_cliente}"
                )[:255],
                entidad_tipo='ConfiguracionMonitores',
                entidad_id='1',
                metadata={
                    'intentos_fallidos': config.intentos_fallidos_box,
                    'ip': ip_cliente,
                },
                request=request,
            )
        except Exception as err:
            logger.warning(f"Error auditando MONITOR_BOX_ACCESO_FALLIDO: {err}")

        restantes = max(0, cls.MAX_INTENTOS_CLAVE_BOX - config.intentos_fallidos_box)
        return 401, {
            'error': 'INVALID_PASSCODE',
            'detail': f'Clave incorrecta. Le quedan {restantes} intento(s).',
            'bloqueado': False,
            'intentos_fallidos': config.intentos_fallidos_box,
            'intentos_restantes': restantes,
            'max_intentos': cls.MAX_INTENTOS_CLAVE_BOX,
        }

    @classmethod
    def obtener_configuracion_admin(cls) -> Dict[str, Any]:
        config = ConfiguracionMonitores.get_solo()
        return {
            'formato_nombre_box': config.formato_nombre_box,
            'voz_admision': config.voz_admision,
            'voz_box': config.voz_box,
            'velocidad_voz': config.velocidad_voz,
            'voces_disponibles': TTSService.VOCES_DISPONIBLES,
            'clave_configurada': bool(config.clave_box_hash),
            'token_version': config.token_version,
            'intentos_fallidos_box': config.intentos_fallidos_box,
            'max_intentos_box': cls.MAX_INTENTOS_CLAVE_BOX,
            'monitor_box_bloqueado': config.monitor_box_bloqueado,
            'bloqueado': config.monitor_box_bloqueado,
            'bloqueado_en': config.bloqueado_en.isoformat() if config.bloqueado_en else None,
            'ultima_ip_fallo': config.ultima_ip_fallo,
            'updated_at': config.updated_at.isoformat() if config.updated_at else None,
        }

    @classmethod
    @transaction.atomic
    def desbloquear_monitor_box(cls, usuario: Any, request: Optional[Any] = None) -> Dict[str, Any]:
        config = ConfiguracionMonitores.get_solo(for_update=True)
        config.monitor_box_bloqueado = False
        config.intentos_fallidos_box = 0
        config.bloqueado_en = None
        config.ultima_ip_fallo = ''
        config.actualizado_por = usuario if (usuario and getattr(usuario, 'is_authenticated', False)) else None
        config.save(update_fields=[
            'monitor_box_bloqueado',
            'intentos_fallidos_box',
            'bloqueado_en',
            'ultima_ip_fallo',
            'actualizado_por',
            'updated_at',
        ])

        try:
            AuditService.registrar_evento(
                accion=AccionAuditoria.MONITOR_BOX_DESBLOQUEADO,
                categoria=CategoriaAuditoria.GESTION,
                usuario=usuario,
                resultado=ResultadoAuditoria.EXITO,
                descripcion='Monitor de Box restituido / desbloqueado por Jefatura',
                entidad_tipo='ConfiguracionMonitores',
                entidad_id='1',
                request=request,
            )
        except Exception as err:
            logger.warning(f"Error auditando MONITOR_BOX_DESBLOQUEADO: {err}")

        emitir_evento_ws(
            'sgtp_monitor_operativo',
            'MONITOR_CONFIG_UPDATED',
            {
                'monitor_box_bloqueado': False,
                'bloqueado': False,
                'intentos_fallidos_box': 0,
                'token_version': config.token_version,
            },
        )
        emitir_evento_ws(
            'sgtp_monitor_box_live',
            'MONITOR_CONFIG_UPDATED',
            {
                'formato_nombre_box': config.formato_nombre_box,
                'voz_admision': config.voz_admision,
                'voz_box': config.voz_box,
                'velocidad_voz': config.velocidad_voz,
                'monitor_box_bloqueado': False,
            },
        )
        return cls.obtener_configuracion_admin()

    @classmethod
    @transaction.atomic
    def actualizar_configuracion(
        cls,
        usuario: Any,
        data: Dict[str, Any],
        request: Optional[Any] = None,
    ) -> Dict[str, Any]:
        config = ConfiguracionMonitores.get_solo(for_update=True)
        passcode_changed = False
        cambios = []

        if 'formato_nombre_box' in data and data['formato_nombre_box'] is not None:
            fmt = str(data['formato_nombre_box']).strip()
            if fmt not in FormatoNombreBox.values:
                raise ValidationError({'formato_nombre_box': f'Formato inválido. Opciones: {FormatoNombreBox.values}'})
            if config.formato_nombre_box != fmt:
                cambios.append({'campo': 'formato_nombre_box', 'anterior': config.formato_nombre_box, 'nuevo': fmt})
                config.formato_nombre_box = fmt

        if 'voz_admision' in data and data['voz_admision'] is not None:
            voz_adm = TTSService.validar_voz(data['voz_admision'])
            if config.voz_admision != voz_adm:
                cambios.append({'campo': 'voz_admision', 'anterior': config.voz_admision, 'nuevo': voz_adm})
                config.voz_admision = voz_adm

        if 'voz_box' in data and data['voz_box'] is not None:
            voz_box = TTSService.validar_voz(data['voz_box'])
            if config.voz_box != voz_box:
                cambios.append({'campo': 'voz_box', 'anterior': config.voz_box, 'nuevo': voz_box})
                config.voz_box = voz_box

        if 'velocidad_voz' in data and data['velocidad_voz'] is not None:
            try:
                vel = float(data['velocidad_voz'])
            except (TypeError, ValueError):
                raise ValidationError({'velocidad_voz': 'La velocidad de voz debe ser numérica.'})
            if vel < TTSService.MIN_SPEED or vel > TTSService.MAX_SPEED:
                raise ValidationError({'velocidad_voz': 'La velocidad de voz debe estar entre 0.85 y 1.15.'})
            vel = round(vel, 2)
            if config.velocidad_voz != vel:
                cambios.append({'campo': 'velocidad_voz', 'anterior': config.velocidad_voz, 'nuevo': vel})
                config.velocidad_voz = vel

        nueva_clave = data.get('nueva_clave_box')
        if nueva_clave is not None and str(nueva_clave) != '':
            clave_limpia = str(nueva_clave).strip()
            if len(clave_limpia) < 4:
                raise ValidationError({'nueva_clave_box': 'La clave del Monitor de Box debe tener al menos 4 caracteres.'})
            config.clave_box_hash = make_password(clave_limpia)
            config.token_version += 1
            config.intentos_fallidos_box = 0
            config.monitor_box_bloqueado = False
            config.bloqueado_en = None
            config.ultima_ip_fallo = ''
            passcode_changed = True
            cambios.append({'campo': 'clave_box', 'nuevo': '***actualizada***'})

        config.actualizado_por = usuario if (usuario and getattr(usuario, 'is_authenticated', False)) else None
        config.save()

        try:
            AuditService.registrar_evento(
                accion=AccionAuditoria.MONITOR_CONFIG_ACTUALIZADA,
                categoria=CategoriaAuditoria.GESTION,
                usuario=usuario,
                resultado=ResultadoAuditoria.EXITO,
                descripcion='Configuración de Monitores de Sala actualizada',
                entidad_tipo='ConfiguracionMonitores',
                entidad_id='1',
                cambios=cambios,
                metadata={'passcode_changed': passcode_changed, 'token_version': config.token_version},
                request=request,
            )
        except Exception as err:
            logger.warning(f"Error auditando MONITOR_CONFIG_ACTUALIZADA: {err}")

        if passcode_changed:
            emitir_evento_ws(
                'sgtp_monitor_box_live',
                'MONITOR_TOKEN_REVOKED',
                {
                    'token_version': config.token_version,
                    'detail': 'La clave de acceso del Monitor de Box fue modificada.',
                },
            )

        public_cfg_payload = {
            'voz_admision': config.voz_admision,
            'voz_box': config.voz_box,
            'velocidad_voz': config.velocidad_voz,
        }
        box_cfg_payload = {
            **public_cfg_payload,
            'formato_nombre_box': config.formato_nombre_box,
        }
        operativo_payload = {
            **box_cfg_payload,
            'monitor_box_bloqueado': config.monitor_box_bloqueado,
            'bloqueado': config.monitor_box_bloqueado,
            'token_version': config.token_version,
        }
        emitir_evento_ws('sgtp_monitor_publico_live', 'MONITOR_CONFIG_UPDATED', public_cfg_payload)
        emitir_evento_ws('sgtp_monitor_box_live', 'MONITOR_CONFIG_UPDATED', box_cfg_payload)
        emitir_evento_ws('sgtp_monitor_operativo', 'MONITOR_CONFIG_UPDATED', operativo_payload)

        return cls.obtener_configuracion_admin()

    # ==========================================================================
    # NOTIFICACIONES EN TIEMPO REAL (WS SANITIZADO + WEB PUSH ZERO PHI)
    # ==========================================================================

    @classmethod
    def notificar_llamado_admision(cls, turno: TurnoRecepcion) -> None:
        payload = {
            **cls._serializar_turno_admision_publico(turno),
            'canal': 'admision',
            'es_rellamado': int(turno.intentos_llamado or 1) > 1,
        }
        emitir_evento_ws('sgtp_monitor_publico_live', 'MONITOR_CALL', payload)
        PushService.notificar_turno(
            numero_llamado=turno.numero_llamado,
            destino='admision',
            intentos=turno.intentos_llamado,
            estado=turno.estado,
        )

    @classmethod
    def notificar_estado_admision(cls, turno: TurnoRecepcion) -> None:
        payload = {
            **cls._serializar_turno_admision_publico(turno),
            'canal': 'admision',
        }
        emitir_evento_ws('sgtp_monitor_publico_live', 'MONITOR_STATUS_CHANGED', payload)
        if turno.estado == EstadoTurnoRecepcion.CANCELADO:
            PushService.notificar_turno(
                numero_llamado=turno.numero_llamado,
                destino='admision',
                intentos=turno.intentos_llamado,
                estado=turno.estado,
            )

    @classmethod
    def notificar_llamado_box(cls, ticket: Ticket, box: Any) -> None:
        box_num = getattr(box, 'numero', None)
        public_payload = {
            **cls._serializar_ticket_box(
                ticket,
                incluir_paciente_display=False,
                box_numero_override=box_num,
            ),
            'canal': 'box',
            'es_rellamado': int(ticket.intentos_llamado or 1) > 1,
        }
        emitir_evento_ws('sgtp_monitor_publico_live', 'MONITOR_CALL', public_payload)

        config = ConfiguracionMonitores.get_solo()
        box_payload = {
            **cls._serializar_ticket_box(
                ticket,
                incluir_paciente_display=True,
                formato_nombre=config.formato_nombre_box,
                box_numero_override=box_num,
            ),
            'canal': 'box',
            'es_rellamado': int(ticket.intentos_llamado or 1) > 1,
        }
        emitir_evento_ws('sgtp_monitor_box_live', 'MONITOR_CALL', box_payload)

        PushService.notificar_turno(
            numero_llamado=ticket.num_totem,
            destino='box',
            box_numero=box_num,
            intentos=ticket.intentos_llamado,
            estado=ticket.estado,
        )

    @classmethod
    def notificar_estado_box(cls, ticket: Ticket, box: Any = None) -> None:
        box_num = getattr(box, 'numero', None) if box is not None else cls.resolver_box_numero(ticket)
        public_payload = {
            **cls._serializar_ticket_box(
                ticket,
                incluir_paciente_display=False,
                box_numero_override=box_num,
            ),
            'canal': 'box',
        }
        emitir_evento_ws('sgtp_monitor_publico_live', 'MONITOR_STATUS_CHANGED', public_payload)

        config = ConfiguracionMonitores.get_solo()
        box_payload = {
            **cls._serializar_ticket_box(
                ticket,
                incluir_paciente_display=True,
                formato_nombre=config.formato_nombre_box,
                box_numero_override=box_num,
            ),
            'canal': 'box',
        }
        emitir_evento_ws('sgtp_monitor_box_live', 'MONITOR_STATUS_CHANGED', box_payload)

        if ticket.estado == EstadoTicket.CANCELADO:
            PushService.notificar_turno(
                numero_llamado=ticket.num_totem,
                destino='box',
                box_numero=box_num,
                intentos=ticket.intentos_llamado,
                estado=ticket.estado,
            )


__all__ = ['MonitorService']
