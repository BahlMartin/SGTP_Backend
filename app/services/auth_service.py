"""
Capa de Servicios de Autenticación, Auditoría de Intentos y Jerarquía de Creación.
"""
import hashlib
import secrets
from typing import Optional, Dict, Any, Tuple
from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.conf import settings
from django.contrib.auth.hashers import check_password, make_password
from django.contrib.auth.password_validation import validate_password as django_validate_password
from django.core.cache import cache
from django.core.exceptions import ValidationError, PermissionDenied
from django.utils import timezone
from app.models.user import Personal, RolPersonal, HabilitacionHoraria
from app.models.audit import AccionAuditoria, ResultadoAuditoria
from app.services.websocket_notifier import notificar_cambio_estado_personal
from app.services.audit_service import AuditService


class AuthenticationService:
    """
    Gestiona el ciclo de vida de credenciales, lockout temporal por (email + IP),
    desbloqueo administrativo, invalidación activa de sesiones y rescate de emergencia.
    """

    LOGIN_UNIFORM_ERROR = "Credenciales inválidas o usuario no habilitado."
    LOCKOUT_MAX_ATTEMPTS = 5
    LOCKOUT_TTL_SECONDS = 15 * 60
    _DUMMY_HASH: Optional[str] = None

    @classmethod
    def _get_dummy_hash(cls) -> str:
        if cls._DUMMY_HASH is None:
            cls._DUMMY_HASH = make_password('__sgtp_dummy_timing_protection_secret__')
        return cls._DUMMY_HASH

    @classmethod
    def _lockout_cache_keys(cls, email: str, ip_cliente: Optional[str]) -> Tuple[str, str]:
        email_norm = (email or '').strip().lower()
        ip_norm = (ip_cliente or 'unknown').strip()
        digest = hashlib.sha256(f"{email_norm}|{ip_norm}".encode('utf-8')).hexdigest()
        return f"auth:fail:{digest}", f"auth:lock:{digest}"

    @classmethod
    def invalidar_accesos_usuario(cls, user: Optional[Personal]) -> None:
        """
        Invalidación activa de sesión HTTP, WebSockets y boxes asignados
        cuando se bloquea, elimina o cambia el rol de un usuario.
        """
        if not user or not getattr(user, 'pk', None):
            return

        from django.contrib.sessions.models import Session
        user_id_str = str(user.pk)
        try:
            for sess in Session.objects.filter(expire_date__gt=timezone.now()).iterator():
                try:
                    data = sess.get_decoded()
                    if str(data.get('_auth_user_id', '')) == user_id_str:
                        sess.delete()
                except Exception:
                    continue
        except Exception:
            pass

        try:
            channel_layer = get_channel_layer()
            if channel_layer:
                async_to_sync(channel_layer.group_send)(
                    f"ws_user_{user.pk}",
                    {"type": "force_disconnect", "code": 4001},
                )
        except Exception:
            pass

        try:
            from app.services.triage_service import TriageService
            TriageService.liberar_boxes_de_personal(user)
        except Exception:
            pass

    @classmethod
    def autenticar_personal(
        cls,
        email: str,
        password: str,
        ip_cliente: Optional[str] = None,
    ) -> Tuple[Optional[Personal], Optional[str]]:
        """
        Autentica un usuario verificando contraseña, estado activo y lockout temporal por (email + IP).
        Retorna (Personal, None) si es exitoso o (None, mensaje_uniforme).
        """
        email_limpio = (email or '').strip()
        fail_key, lock_key = cls._lockout_cache_keys(email_limpio, ip_cliente)

        if cache.get(lock_key):
            check_password(password or '', cls._get_dummy_hash())
            AuditService.registrar_evento(
                accion=AccionAuditoria.LOGIN_FALLIDO,
                email_intentado=email_limpio,
                resultado=ResultadoAuditoria.DENEGADO,
                descripcion='Intento de acceso durante lockout temporal por (email + IP)',
                metadata={'motivo': 'Lockout temporal en caché'}
            )
            return None, cls.LOGIN_UNIFORM_ERROR

        try:
            user = Personal.objects.get(email__iexact=email_limpio)
        except Personal.DoesNotExist:
            # Mitigar timing side-channel ejecutando verificación contra hash dummy
            check_password(password or '', cls._get_dummy_hash())
            fails = (cache.get(fail_key) or 0) + 1
            cache.set(fail_key, fails, cls.LOCKOUT_TTL_SECONDS)
            if fails >= cls.LOCKOUT_MAX_ATTEMPTS:
                cache.set(lock_key, 1, cls.LOCKOUT_TTL_SECONDS)
            AuditService.registrar_evento(
                accion=AccionAuditoria.LOGIN_FALLIDO,
                email_intentado=email_limpio,
                resultado=ResultadoAuditoria.FALLO,
                descripcion='Intento de inicio de sesión con credenciales inválidas',
                metadata={'motivo': 'Usuario no encontrado'}
            )
            return None, cls.LOGIN_UNIFORM_ERROR

        # Si el usuario fue deshabilitado administrativamente
        if not user.activo:
            check_password(password or '', cls._get_dummy_hash())
            AuditService.registrar_evento(
                accion=AccionAuditoria.LOGIN_FALLIDO,
                usuario=user,
                resultado=ResultadoAuditoria.DENEGADO,
                descripcion='Intento de acceso con cuenta deshabilitada o bloqueada',
                metadata={'motivo': 'Cuenta bloqueada o inactiva'}
            )
            return None, cls.LOGIN_UNIFORM_ERROR

        # Validación de contraseña
        if not user.check_password(password):
            fails = (cache.get(fail_key) or 0) + 1
            cache.set(fail_key, fails, cls.LOCKOUT_TTL_SECONDS)
            if fails >= cls.LOCKOUT_MAX_ATTEMPTS:
                cache.set(lock_key, 1, cls.LOCKOUT_TTL_SECONDS)
                AuditService.registrar_evento(
                    accion=AccionAuditoria.CUENTA_BLOQUEADA_AUTO,
                    usuario=user,
                    resultado=ResultadoAuditoria.FALLO,
                    descripcion='Lockout temporal activado tras 5 intentos fallidos desde la misma IP',
                    metadata={'intentos': fails, 'ttl_segundos': cls.LOCKOUT_TTL_SECONDS}
                )
            else:
                AuditService.registrar_evento(
                    accion=AccionAuditoria.LOGIN_FALLIDO,
                    usuario=user,
                    resultado=ResultadoAuditoria.FALLO,
                    descripcion=f'Contraseña incorrecta (intento {fails} de {cls.LOCKOUT_MAX_ATTEMPTS})',
                    metadata={'intento': fails}
                )
            return None, cls.LOGIN_UNIFORM_ERROR

        # Login exitoso: limpiar lockout en caché y contador heredado si existía
        cache.delete(fail_key)
        cache.delete(lock_key)
        tenia_intentos_previos = (user.cant_intentos or 0) > 0
        user.resetear_intentos()
        if tenia_intentos_previos:
            notificar_cambio_estado_personal(user, accion='INTENTOS_RESETEADOS')

        AuditService.registrar_evento(
            accion=AccionAuditoria.LOGIN_EXITOSO,
            usuario=user,
            resultado=ResultadoAuditoria.EXITO,
            descripcion='Inicio de sesión exitoso',
            metadata={'metodo': 'Contraseña institucional'}
        )
        return user, None

    @classmethod
    def desbloquear_cuenta(
        cls,
        id_personal: int,
        solicitante: Personal
    ) -> Personal:
        """
        Desbloqueo manual con jerarquía estricta:
        - Admin: cualquier rol.
        - Jefa: Admision, Box y Secretaria (no Admin/Jefa).
        - Secretaria: exclusivamente Admision y Box.
        """
        if solicitante.rol not in [RolPersonal.ADMIN, RolPersonal.JEFA, RolPersonal.SECRETARIA]:
            AuditService.registrar_evento(
                accion=AccionAuditoria.USUARIO_DESBLOQUEADO,
                usuario=solicitante,
                resultado=ResultadoAuditoria.DENEGADO,
                descripcion='Intento no autorizado de desbloquear cuenta',
                metadata={'id_personal_objetivo': id_personal}
            )
            raise PermissionDenied("No tiene permisos para desbloquear cuentas de personal.")

        try:
            personal = Personal.objects.get(pk=id_personal)
        except Personal.DoesNotExist:
            raise ValidationError(f"Personal con ID {id_personal} no encontrado.")

        if solicitante.rol == RolPersonal.JEFA and personal.rol in [RolPersonal.ADMIN, RolPersonal.JEFA]:
            raise PermissionDenied(
                "Restricción RBAC: La Jefa no puede desbloquear cuentas de Administrador o Jefatura."
            )
        if solicitante.rol == RolPersonal.SECRETARIA and personal.rol not in [RolPersonal.ADMISION, RolPersonal.BOX]:
            raise PermissionDenied(
                "Restricción RBAC: Secretaría solo puede desbloquear cuentas de Admisión o Box."
            )

        intentos_previos = personal.cant_intentos
        personal.desbloquear()
        notificar_cambio_estado_personal(personal, accion='DESBLOQUEADO')

        AuditService.registrar_evento(
            accion=AccionAuditoria.USUARIO_DESBLOQUEADO,
            usuario=solicitante,
            resultado=ResultadoAuditoria.EXITO,
            descripcion=f'Desbloqueo manual de cuenta: {personal.email}',
            entidad_tipo='Personal',
            entidad_id=personal.pk,
            cambios=[
                {'campo': 'Estado de cuenta', 'antes': 'Bloqueada', 'despues': 'Activa'},
                {'campo': 'Intentos fallidos', 'antes': str(intentos_previos), 'despues': '0'}
            ],
            metadata={'usuario_desbloqueado': personal.email, 'rol': personal.rol}
        )
        return personal

    @classmethod
    def bloquear_cuenta(
        cls,
        id_personal: int,
        solicitante: Personal
    ) -> Personal:
        """
        Bloqueo manual de cuenta permitido para Jefa y Admin.
        Aplica jerarquía RBAC: Jefa no puede bloquearse a sí misma ni a Admin/Jefa.
        """
        if solicitante.rol not in [RolPersonal.ADMIN, RolPersonal.JEFA]:
            raise PermissionDenied("No tiene permisos para bloquear cuentas de personal.")

        if solicitante.pk == id_personal:
            raise PermissionDenied("No puede bloquear su propia cuenta de usuario.")

        try:
            personal = Personal.objects.get(pk=id_personal)
        except Personal.DoesNotExist:
            raise ValidationError(f"Personal con ID {id_personal} no encontrado.")

        if solicitante.rol == RolPersonal.JEFA and personal.rol in [RolPersonal.ADMIN, RolPersonal.JEFA]:
            raise PermissionDenied("Restricción RBAC: La Jefa no tiene permisos para bloquear cuentas de Administrador o Jefatura.")

        personal.bloquear()
        notificar_cambio_estado_personal(personal, accion='BLOQUEADO')

        AuditService.registrar_evento(
            accion=AccionAuditoria.USUARIO_BLOQUEADO,
            usuario=solicitante,
            resultado=ResultadoAuditoria.EXITO,
            descripcion=f'Bloqueo administrativo manual: {personal.email}',
            entidad_tipo='Personal',
            entidad_id=personal.pk,
            cambios=[
                {'campo': 'Estado de cuenta', 'antes': 'Activa', 'despues': 'Bloqueada'}
            ],
            metadata={'usuario_bloqueado': personal.email, 'rol': personal.rol}
        )
        return personal

    @classmethod
    def autodesbloqueo_emergencia(
        cls,
        email: str,
        token_emergencia: str,
        ip_cliente: Optional[str] = None,
    ) -> Personal:
        """
        Mecanismo seguro de autodesbloqueo de emergencia con token criptográfico.
        Reservado estrictamente para los roles 'Admin' y 'Jefa'.
        Responde con error uniforme ante fallos para prevenir enumeración de usuarios/roles.
        """
        mensaje_denegado = "No se pudo completar el desbloqueo de emergencia."
        secreto_configurado = getattr(settings, 'EMERGENCY_UNLOCK_SECRET_TOKEN', None)
        if not secreto_configurado or not token_emergencia:
            raise PermissionDenied(mensaje_denegado)

        # Comparación en tiempo constante para mitigar ataques de temporización (timing attacks)
        if not secrets.compare_digest(token_emergencia.strip(), secreto_configurado.strip()):
            AuditService.registrar_evento(
                accion=AccionAuditoria.DESBLOQUEO_EMERGENCIA,
                email_intentado=email,
                resultado=ResultadoAuditoria.FALLO,
                descripcion='Intento de autodesbloqueo de emergencia con token inválido',
                metadata={'email': email}
            )
            raise PermissionDenied(mensaje_denegado)

        try:
            personal = Personal.objects.get(email__iexact=email.strip())
        except Personal.DoesNotExist:
            raise PermissionDenied(mensaje_denegado)

        # Exclusivo para 'Admin' o 'Jefa'
        if personal.rol not in [RolPersonal.ADMIN, RolPersonal.JEFA]:
            AuditService.registrar_evento(
                accion=AccionAuditoria.DESBLOQUEO_EMERGENCIA,
                usuario=personal,
                resultado=ResultadoAuditoria.DENEGADO,
                descripcion=f'Intento de autodesbloqueo con rol no autorizado ({personal.rol})',
                metadata={'rol': personal.rol}
            )
            raise PermissionDenied(mensaje_denegado)

        personal.desbloquear()
        if ip_cliente:
            fail_key, lock_key = cls._lockout_cache_keys(personal.email, ip_cliente)
            cache.delete(fail_key)
            cache.delete(lock_key)
        notificar_cambio_estado_personal(personal, accion='DESBLOQUEO_EMERGENCIA')

        AuditService.registrar_evento(
            accion=AccionAuditoria.DESBLOQUEO_EMERGENCIA,
            usuario=personal,
            resultado=ResultadoAuditoria.EXITO,
            descripcion=f'Desbloqueo de emergencia ejecutado con éxito para {personal.email}',
            entidad_tipo='Personal',
            entidad_id=personal.pk,
            cambios=[
                {'campo': 'Estado de cuenta', 'antes': 'Bloqueada', 'despues': 'Activa'}
            ],
            metadata={'rol': personal.rol}
        )
        return personal

    @classmethod
    def crear_personal(
        cls,
        datos: Dict[str, Any],
        creador: Personal
    ) -> Personal:
        """
        Aplica la Jerarquía estricta de Creación de Usuarios:
        - 'Jefa' puede crear personal asistencial ('Admision', 'Box', 'Secretaria').
        - 'Jefa' tiene estrictamente prohibido asignar o crear usuarios con rol 'Jefa' o 'Admin'.
        - 'Admin' puede crear cualquier rol.
        """
        rol_destino = datos.get('rol')

        if creador.rol == RolPersonal.JEFA:
            if rol_destino in [RolPersonal.JEFA, RolPersonal.ADMIN]:
                raise PermissionDenied(
                    f"Violación de jerarquía: Una usuaria con rol 'Jefa' no puede crear o asignar el rol '{rol_destino}'. "
                    "Dicha facultad corresponde exclusivamente al rol 'Admin'."
                )
        elif creador.rol != RolPersonal.ADMIN:
            raise PermissionDenied("Solo usuarios con rol 'Admin' o 'Jefa' pueden crear nuevo personal.")

        password = datos.pop('password', None)
        dias_laborales = datos.pop('dias_laborales', [0, 1, 2, 3, 4])
        user = Personal(**datos)
        if password:
            django_validate_password(password, user=user)
            user.set_password(password)
        else:
            user.set_unusable_password()

        user.full_clean()
        user.save()

        # Persistir días laborales asignados
        if dias_laborales is not None:
            from app.models.user import DiaLaboralPersonal
            for d in set(dias_laborales):
                DiaLaboralPersonal.objects.create(personal=user, dia_semana=d)

        notificar_cambio_estado_personal(user, accion='CREADO')

        AuditService.registrar_evento(
            accion=AccionAuditoria.USUARIO_CREADO,
            usuario=creador,
            resultado=ResultadoAuditoria.EXITO,
            descripcion=f'Creación de personal asistencial: {user.nombre} {user.apellidos} ({user.rol})',
            entidad_tipo='Personal',
            entidad_id=user.pk,
            metadata={
                'nuevo_usuario': user.email,
                'rol': user.rol,
                'dni': user.dni,
                'matricula': user.matricula or ''
            }
        )
        return user


__all__ = ['AuthenticationService']
