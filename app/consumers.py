import asyncio
import json
import logging
from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncWebsocketConsumer
from django.contrib.auth import get_user_model
from django.core import signing
from django.core.cache import cache
from django.core.serializers.json import DjangoJSONEncoder
from django.db import close_old_connections
from app.models.user import RolPersonal

logger = logging.getLogger('app.consumers')
User = get_user_model()


class BaseHospitalConsumer(AsyncWebsocketConsumer):
    """
    Consumidor base con autenticación obligatoria por ticket firmado de un solo uso
    (salvo canales explícitamente públicos con requires_auth=False), RBAC por rol
    y protección contra broadcasts antes de autenticar.
    """
    group_name = None
    requires_auth = True
    allowed_roles = None
    AUTH_TIMEOUT_SECONDS = 5

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.is_authenticated = False
        self.auth_timeout_task = None
        self.user_group_name = None

    def _resolve_group_name(self, user):
        return self.group_name

    @database_sync_to_async
    def _get_active_user(self, user_id):
        close_old_connections()
        try:
            return User.objects.get(pk=user_id, activo=True)
        except Exception:
            return None

    @database_sync_to_async
    def _get_valid_scope_user(self):
        close_old_connections()
        user = self.scope.get('user')
        if not user or not getattr(user, 'is_authenticated', False):
            return None
        try:
            return User.objects.get(pk=user.pk, activo=True)
        except Exception:
            return None

    async def _cancel_auth_timeout(self):
        if self.auth_timeout_task and not self.auth_timeout_task.done():
            self.auth_timeout_task.cancel()

    async def _fail_auth(self, code: int, detail: str):
        await self._cancel_auth_timeout()
        await self.send(text_data=json.dumps({
            'type': 'AUTH_ERROR',
            'detail': detail,
        }))
        await self.close(code=code)

    async def _complete_authentication(self, user):
        self.scope['user'] = user
        self.is_authenticated = True
        resolved_group = self._resolve_group_name(user)
        if resolved_group:
            self.group_name = resolved_group
            await self.channel_layer.group_add(self.group_name, self.channel_name)
        self.user_group_name = f"ws_user_{user.pk}"
        await self.channel_layer.group_add(self.user_group_name, self.channel_name)
        await self.send(text_data=json.dumps({
            'type': 'AUTH_SUCCESS',
            'email': getattr(user, 'email', ''),
            'rol': getattr(user, 'rol', ''),
        }))

    async def _wait_for_auth(self):
        try:
            await asyncio.sleep(self.AUTH_TIMEOUT_SECONDS)
            if not self.is_authenticated:
                logger.warning(f"[WebSocket] {self.__class__.__name__}: Timeout AUTH agotado ({self.channel_name})")
                await self.send(text_data=json.dumps({
                    'type': 'AUTH_ERROR',
                    'detail': 'Tiempo de espera de autenticación agotado',
                }))
                await self.close(code=4001)
        except asyncio.CancelledError:
            pass

    async def connect(self):
        if not self.requires_auth:
            if self.group_name:
                await self.channel_layer.group_add(self.group_name, self.channel_name)
            await self.accept()
            logger.info(f"[WebSocket] Conectado (público): {self.__class__.__name__} ({self.channel_name})")
            return

        # Aceptar sin group_add hasta completar autenticación y validación de rol
        await self.accept()
        user = await self._get_valid_scope_user()
        if user is not None:
            if self.allowed_roles is not None and getattr(user, 'rol', None) not in self.allowed_roles:
                await self._fail_auth(code=4003, detail='Rol no autorizado para este canal.')
                return
            await self._complete_authentication(user)
            return

        self.auth_timeout_task = asyncio.create_task(self._wait_for_auth())
        logger.info(f"[WebSocket] {self.__class__.__name__}: esperando AUTH ({self.channel_name})")

    async def disconnect(self, close_code):
        await self._cancel_auth_timeout()
        if not self.requires_auth or self.is_authenticated:
            if self.group_name:
                await self.channel_layer.group_discard(self.group_name, self.channel_name)
            if self.user_group_name:
                await self.channel_layer.group_discard(self.user_group_name, self.channel_name)
        logger.info(f"[WebSocket] Desconectado: {self.__class__.__name__} código={close_code}")

    async def broadcast_event(self, event):
        """
        Handler genérico para enviar mensajes transmitidos por el group_send de Channel Layer.
        Descarta mensajes si el canal requiere autenticación y aún no fue autenticado.
        """
        if self.requires_auth and not self.is_authenticated:
            return
        payload = event.get('payload', {})
        await self.send(text_data=json.dumps(payload, cls=DjangoJSONEncoder))

    async def force_disconnect(self, event):
        """Cierra el socket inmediatamente ante revocación de sesión/bloqueo."""
        await self.close(code=event.get('code', 4001))

    async def receive(self, text_data=None, bytes_data=None):
        """
        Procesa mensajes entrantes desde el cliente:
        - Ping / Pong
        - Autenticación por ticket efímero ({ type: 'AUTH', ticket: '...' })
        """
        try:
            data = json.loads(text_data) if text_data else {}
            msg_type = data.get('type')

            if msg_type == 'ping':
                await self.send(text_data=json.dumps({'type': 'pong', 'timestamp': data.get('timestamp')}))
                return

            if msg_type == 'AUTH':
                await self._cancel_auth_timeout()
                if not self.requires_auth:
                    return

                ticket = data.get('ticket')
                if not isinstance(ticket, str) or not ticket.strip():
                    await self._fail_auth(code=4001, detail='Ticket WebSocket ausente o inválido.')
                    return

                try:
                    payload = signing.loads(ticket.strip(), salt='sgtp.ws', max_age=30)
                except (signing.BadSignature, signing.SignatureExpired, TypeError, ValueError):
                    await self._fail_auth(code=4001, detail='Ticket WebSocket inválido o expirado.')
                    return

                if not isinstance(payload, dict) or not payload.get('uid') or not payload.get('n'):
                    await self._fail_auth(code=4001, detail='Ticket WebSocket malformado.')
                    return

                nonce_fresh = await cache.aadd(f"wsjti:{payload['n']}", 1, 60)
                if not nonce_fresh:
                    await self._fail_auth(code=4001, detail='Ticket WebSocket ya utilizado.')
                    return

                user = await self._get_active_user(payload['uid'])
                if user is None:
                    await self._fail_auth(code=4001, detail='Usuario inválido o inactivo.')
                    return

                if self.allowed_roles is not None and getattr(user, 'rol', None) not in self.allowed_roles:
                    await self._fail_auth(code=4003, detail='Rol no autorizado para este canal.')
                    return

                await self._complete_authentication(user)
                return

        except Exception as e:
            logger.warning(f"[{self.__class__.__name__}] Error procesando mensaje: {e}")


class TicketEventsConsumer(BaseHospitalConsumer):
    """
    Transmite en tiempo real eventos del ciclo de vida de tickets y triage:
    - Creación de ticket
    - Llamados a box
    - Cambios de estado (Espera, Atención, Completado, Cancelado)
    """
    requires_auth = True
    allowed_roles = {RolPersonal.ADMISION, RolPersonal.BOX, RolPersonal.JEFA, RolPersonal.ADMIN}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.group_name = 'sgtp_tickets_live'


class BoxStatusConsumer(BaseHospitalConsumer):
    """
    Transmite en tiempo real el estado de los boxes hospitalarios:
    - Ocupado / Libre
    - Paciente en atención
    - Conexión y desconexión de técnicos
    """
    requires_auth = True
    allowed_roles = {RolPersonal.BOX, RolPersonal.JEFA, RolPersonal.ADMIN}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.group_name = 'sgtp_boxes_live'


class QueueEventsConsumer(BaseHospitalConsumer):
    """
    Transmite la cola multibox centralizada para personal asistencial.
    """
    requires_auth = True
    allowed_roles = {RolPersonal.ADMISION, RolPersonal.BOX, RolPersonal.JEFA, RolPersonal.ADMIN}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.group_name = 'sgtp_queue_live'


class LabResultsConsumer(BaseHospitalConsumer):
    """
    Transmite alertas sanitizadas de estudios de laboratorio (solo recarga, sin PHI).
    """
    requires_auth = True
    allowed_roles = {RolPersonal.JEFA, RolPersonal.ADMIN}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.group_name = 'sgtp_lab_live'


class ReportsConsumer(BaseHospitalConsumer):
    """
    Transmite señales de recarga de métricas y reportes en tiempo real (sin PHI).
    """
    requires_auth = True
    allowed_roles = {RolPersonal.SECRETARIA, RolPersonal.JEFA, RolPersonal.ADMIN}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.group_name = 'sgtp_reports_live'


class MonitorOperativoConsumer(BaseHospitalConsumer):
    """
    Transmite métricas globales en tiempo real para el panel
    de Monitoreo Operativo (Jefa y Admin).
    """
    requires_auth = True
    allowed_roles = {RolPersonal.JEFA, RolPersonal.ADMIN}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.group_name = 'sgtp_monitor_operativo'


class AuditoriaEventsConsumer(BaseHospitalConsumer):
    """
    Transmite en tiempo real eventos de auditoría y actividad operacional.
    Exclusivo para roles Admin y Jefa.
    - Admin se une al grupo 'sgtp_auditoria_admin' (recibe todos los eventos).
    - Jefa se une al grupo 'sgtp_auditoria_jefa' (nunca recibe eventos de Admin).
    """
    requires_auth = True
    allowed_roles = {RolPersonal.JEFA, RolPersonal.ADMIN}

    def _resolve_group_name(self, user):
        return 'sgtp_auditoria_admin' if getattr(user, 'rol', None) == RolPersonal.ADMIN else 'sgtp_auditoria_jefa'


class MonitorPublicoConsumer(BaseHospitalConsumer):
    """
    Canal público en tiempo real para Monitor de Admisión y seguimiento móvil QR (/mi-turno).
    Emite exclusivamente eventos sanitizados SIN PHI.
    """
    requires_auth = False
    allowed_roles = None

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.group_name = 'sgtp_monitor_publico_live'


class MonitorBoxConsumer(BaseHospitalConsumer):
    """
    Canal en tiempo real para el Monitor de Sala de Boxes (incluye paciente_display).
    Exige autenticación mediante mensaje { type: 'MONITOR_AUTH', token } con timeout de 5s
    o cierre con código 4003.
    """
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.group_name = 'sgtp_monitor_box_live'
        self.auth_timeout_task = None
        self.is_authenticated = False

    @database_sync_to_async
    def _validate_monitor_token(self, token):
        from app.services.monitor_service import MonitorService
        return MonitorService.validar_token_monitor_box(token)

    async def connect(self):
        await self.accept()
        logger.info(f"[WebSocket] MonitorBox: Conexión abierta, esperando MONITOR_AUTH ({self.channel_name})")
        self.auth_timeout_task = asyncio.create_task(self._wait_for_auth())

    async def _wait_for_auth(self):
        try:
            await asyncio.sleep(5)
            if not self.is_authenticated:
                logger.warning(f"[WebSocket] MonitorBox: Timeout de autenticación agotado ({self.channel_name})")
                await self.send(text_data=json.dumps({
                    'type': 'AUTH_ERROR',
                    'detail': 'Tiempo de espera de autenticación agotado'
                }))
                await self.close(code=4003)
        except asyncio.CancelledError:
            pass

    async def receive(self, text_data=None, bytes_data=None):
        try:
            data = json.loads(text_data) if text_data else {}
            msg_type = data.get('type')

            if msg_type == 'ping':
                await self.send(text_data=json.dumps({'type': 'pong', 'timestamp': data.get('timestamp')}))
                return

            if msg_type == 'MONITOR_AUTH':
                if self.auth_timeout_task and not self.auth_timeout_task.done():
                    self.auth_timeout_task.cancel()

                token = data.get('token', '')
                is_valid = await self._validate_monitor_token(token)
                if is_valid:
                    self.is_authenticated = True
                    await self.channel_layer.group_add(self.group_name, self.channel_name)
                    await self.send(text_data=json.dumps({'type': 'AUTH_SUCCESS'}))
                    logger.info(f"[WebSocket] MonitorBox: Token autorizado ({self.channel_name})")
                else:
                    await self.send(text_data=json.dumps({
                        'type': 'AUTH_ERROR',
                        'detail': 'Token de Monitor de Box inválido o revocado'
                    }))
                    await self.close(code=4003)
                return
        except Exception as e:
            logger.warning(f"[MonitorBoxConsumer] Error procesando mensaje: {e}")

    async def disconnect(self, close_code):
        if self.auth_timeout_task and not self.auth_timeout_task.done():
            self.auth_timeout_task.cancel()
        if self.is_authenticated and self.group_name:
            await self.channel_layer.group_discard(self.group_name, self.channel_name)
        logger.info(f"[WebSocket] Desconectado: MonitorBoxConsumer código={close_code}")
