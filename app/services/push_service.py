"""
Servicio de notificaciones Web Push (VAPID) con cero exposición de PHI
y despacho asíncrono no bloqueante.
"""
import json
import logging
import re
import threading
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import close_old_connections
from django.utils import timezone
from pywebpush import WebPushException, webpush

from app.models.monitor import SuscripcionPushTurno

logger = logging.getLogger('app.services.push')

PREFIJO_CANONICO_MAP = {
    'ext': 'Ext',
    'g': 'G',
    'med': 'Med',
    'csl': 'Csl',
}


def _normalizar_numero_push(raw: Any) -> str:
    clean = str(raw or '').strip()
    if not clean:
        return ''
    match = re.match(r'^(Ext|G|Med|Csl)[-\s]*(\d+)$', clean, re.IGNORECASE)
    if match:
        pref_raw, num_raw = match.groups()
        pref = PREFIJO_CANONICO_MAP.get(pref_raw.lower(), pref_raw)
        return f"{pref}-{int(num_raw):02d}"
    return clean


ALLOWED_PUSH_EXACT_HOSTS = frozenset({
    'fcm.googleapis.com',
    'android.googleapis.com',
    'updates.push.services.mozilla.com',
    'push.services.mozilla.com',
    'web.push.apple.com',
})

ALLOWED_PUSH_SUFFIX_HOSTS = (
    'push.services.mozilla.com',
    'notify.windows.com',
    'push.apple.com',
    'fcm.googleapis.com',
)


def validar_endpoint_push(endpoint: str) -> str:
    """
    Valida que el endpoint Web Push sea HTTPS, sin credenciales ni puertos arbitrarios
    y pertenezca a la allowlist oficial de servicios Push (mitigación SSRF).
    """
    clean = str(endpoint or '').strip()
    if not clean or len(clean) > 2048:
        raise ValidationError('Endpoint Web Push ausente o demasiado extenso.')

    parsed = urlparse(clean)
    if parsed.scheme != 'https':
        raise ValidationError('El endpoint Web Push debe utilizar esquema HTTPS.')
    if parsed.username or parsed.password:
        raise ValidationError('El endpoint Web Push no debe contener credenciales en la URL.')
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValidationError('Puerto inválido en endpoint Web Push.') from exc
    if port not in (None, 443):
        raise ValidationError('El endpoint Web Push solo permite puerto estándar 443.')

    host = (parsed.hostname or '').strip('.').lower()
    if not host:
        raise ValidationError('Host inválido en endpoint Web Push.')

    if host in ALLOWED_PUSH_EXACT_HOSTS or any(
        host == suffix or host.endswith(f'.{suffix}') for suffix in ALLOWED_PUSH_SUFFIX_HOSTS
    ):
        return clean

    raise ValidationError('Host de endpoint Web Push no permitido.')


class PushService:
    """
    Gestiona suscripciones Web Push anónimas por fecha/turno y envía alertas
    en hilos daemon con timeout de 3 segundos. Nunca incluye PHI.
    """

    TIMEOUT_SECONDS = 3
    MAX_SUSCRIPCIONES_POR_TURNO = 15

    @classmethod
    def esta_habilitado(cls) -> bool:
        pub = str(getattr(settings, 'VAPID_PUBLIC_KEY', '') or '').strip()
        priv = str(getattr(settings, 'VAPID_PRIVATE_KEY', '') or '').strip()
        return bool(pub and priv)

    @classmethod
    def limpiar_suscripciones_antiguas(cls, fecha_ref=None) -> int:
        hoy = fecha_ref or timezone.localdate()
        deleted_count, _ = SuscripcionPushTurno.objects.filter(fecha__lt=hoy).delete()
        return deleted_count

    @classmethod
    def eliminar_suscripciones_turno(cls, numero_llamado: str, fecha_ref=None) -> int:
        hoy = fecha_ref or timezone.localdate()
        cls.limpiar_suscripciones_antiguas(hoy)
        numero_norm = _normalizar_numero_push(numero_llamado)
        if not numero_norm:
            return 0
        deleted_count, _ = SuscripcionPushTurno.objects.filter(
            fecha=hoy,
            numero_llamado=numero_norm,
        ).delete()
        return deleted_count

    @classmethod
    def suscribir(
        cls,
        numero_llamado: str,
        endpoint: str,
        p256dh: str,
        auth: str,
    ) -> SuscripcionPushTurno:
        hoy = timezone.localdate()
        cls.limpiar_suscripciones_antiguas(hoy)

        endpoint_valido = validar_endpoint_push(endpoint)
        numero_norm = _normalizar_numero_push(numero_llamado)

        ya_existe = SuscripcionPushTurno.objects.filter(
            fecha=hoy,
            endpoint=endpoint_valido,
            numero_llamado=numero_norm,
        ).exists()
        if not ya_existe:
            total_turno = SuscripcionPushTurno.objects.filter(
                fecha=hoy,
                numero_llamado=numero_norm,
                activa=True,
            ).count()
            if total_turno >= cls.MAX_SUSCRIPCIONES_POR_TURNO:
                raise ValidationError(
                    'Se alcanzó el límite máximo de suscripciones push para este turno.'
                )

        sub, _ = SuscripcionPushTurno.objects.update_or_create(
            fecha=hoy,
            endpoint=endpoint_valido,
            numero_llamado=numero_norm,
            defaults={
                'p256dh': p256dh.strip(),
                'auth': auth.strip(),
                'activa': True,
            },
        )
        return sub

    @classmethod
    def desuscribir(cls, endpoint: str, numero_llamado: Optional[str] = None) -> int:
        hoy = timezone.localdate()
        qs = SuscripcionPushTurno.objects.filter(
            fecha=hoy,
            endpoint=str(endpoint or '').strip(),
            activa=True,
        )
        if numero_llamado:
            qs = qs.filter(numero_llamado=_normalizar_numero_push(numero_llamado))
        return qs.update(activa=False)

    @classmethod
    def construir_payload(
        cls,
        numero_llamado: str,
        destino: str,
        box_numero: Optional[int] = None,
        intentos: int = 1,
        estado: str = '',
    ) -> Dict[str, Any]:
        """
        Construye el payload de notificación Web Push estrictamente SIN PHI.
        """
        numero_norm = _normalizar_numero_push(numero_llamado)
        intentos_int = int(intentos or 1)

        if estado == 'Cancelado':
            body = f"Tu turno {numero_norm} fue cancelado por ausencia"
        elif destino == 'box' and box_numero is not None:
            base = f"Tu turno {numero_norm}: pasá al Box {box_numero}"
            if intentos_int == 2:
                body = f"2° llamado · {base}"
            elif intentos_int >= 3:
                body = f"Último llamado · {base}"
            else:
                body = base
        else:
            base = f"Tu turno {numero_norm}: acercate a Admisión"
            if intentos_int == 2:
                body = f"2° llamado · {base}"
            elif intentos_int >= 3:
                body = f"Último llamado · {base}"
            else:
                body = base

        return {
            'title': f"SGTP · Turno {numero_norm}",
            'body': body,
            'numero_llamado': numero_norm,
            'destino': destino,
            'box_numero': box_numero,
            'intentos_llamado': intentos_int,
            'estado': estado,
            'tag': f"sgtp-turno-{numero_norm}",
            'url': '/mi-turno',
        }

    @classmethod
    def _enviar_uno(
        cls,
        sub: Dict[str, Any],
        payload_json: str,
        vapid_private_key: str,
        vapid_claims: Dict[str, str],
    ) -> None:
        try:
            endpoint_valido = validar_endpoint_push(sub.get('endpoint', ''))
        except ValidationError as exc:
            logger.warning(f"Suscripción WebPush bloqueada por SSRF guard (id={sub.get('id')}): {exc}")
            return

        subscription_info = {
            'endpoint': endpoint_valido,
            'keys': {
                'p256dh': sub['p256dh'],
                'auth': sub['auth'],
            },
        }
        try:
            webpush(
                subscription_info=subscription_info,
                data=payload_json,
                vapid_private_key=vapid_private_key,
                vapid_claims=dict(vapid_claims),
                timeout=cls.TIMEOUT_SECONDS,
            )
        except WebPushException as exc:
            status_code = getattr(getattr(exc, 'response', None), 'status_code', None)
            if status_code in (404, 410):
                try:
                    SuscripcionPushTurno.objects.filter(id=sub['id']).update(activa=False)
                except Exception as db_err:
                    logger.warning(f"No se pudo desactivar suscripción expirada {sub['id']}: {db_err}")
            else:
                logger.warning(f"Error WebPush ({status_code}) para {sub['endpoint'][:60]}: {exc}")
        except Exception as exc:
            logger.warning(f"Fallo inesperado enviando WebPush: {exc}")

    @classmethod
    def _enviar_lote(
        cls,
        subs: List[Dict[str, Any]],
        payload_dict: Dict[str, Any],
        vapid_private_key: str,
        vapid_claims: Dict[str, str],
    ) -> None:
        close_old_connections()
        try:
            payload_json = json.dumps(payload_dict)
            for sub in subs:
                cls._enviar_uno(sub, payload_json, vapid_private_key, vapid_claims)
        finally:
            close_old_connections()

    @classmethod
    def notificar_turno(
        cls,
        numero_llamado: str,
        destino: str,
        box_numero: Optional[int] = None,
        intentos: int = 1,
        estado: str = '',
    ) -> None:
        if not cls.esta_habilitado():
            return

        numero_norm = _normalizar_numero_push(numero_llamado)
        if not numero_norm:
            return

        hoy = timezone.localdate()
        cls.limpiar_suscripciones_antiguas(hoy)
        subs = list(
            SuscripcionPushTurno.objects.filter(
                fecha=hoy,
                numero_llamado=numero_norm,
                activa=True,
            ).values('id', 'endpoint', 'p256dh', 'auth')
        )
        if not subs:
            return

        payload = cls.construir_payload(
            numero_llamado=numero_norm,
            destino=destino,
            box_numero=box_numero,
            intentos=intentos,
            estado=estado,
        )
        vapid_private = str(getattr(settings, 'VAPID_PRIVATE_KEY', '') or '').strip()
        vapid_subject = str(getattr(settings, 'VAPID_SUBJECT', 'mailto:sgtp@hospital.local') or '').strip()
        vapid_claims = {'sub': vapid_subject}

        thread = threading.Thread(
            target=cls._enviar_lote,
            args=(subs, payload, vapid_private, vapid_claims),
            daemon=True,
        )
        thread.start()


__all__ = ['PushService', 'validar_endpoint_push']
