"""
Variables de contexto y resolución de red para auditoría operacional (SGTP).
Ubicado en core para evitar ciclos de importación entre middlewares y servicios.
"""
import ipaddress
import secrets
from typing import Tuple
from contextvars import ContextVar
from django.conf import settings
from django.http import HttpRequest

audit_client_ip: ContextVar[str] = ContextVar('audit_client_ip', default='127.0.0.1')
audit_ip_chain: ContextVar[str] = ContextVar('audit_ip_chain', default='')
audit_ip_trusted: ContextVar[bool] = ContextVar('audit_ip_trusted', default=True)
audit_user_agent: ContextVar[str] = ContextVar('audit_user_agent', default='')
audit_device_summary: ContextVar[str] = ContextVar('audit_device_summary', default='')


def _normalizar_ip_valida(valor: str) -> str:
    """Valida y normaliza una dirección IPv4/IPv6; retorna cadena vacía si es inválida."""
    candidato = (valor or '').strip()
    if not candidato:
        return ''
    try:
        return str(ipaddress.ip_address(candidato))
    except ValueError:
        return ''


def resolver_ip_cliente(request: HttpRequest) -> Tuple[str, str, bool]:
    """
    Determina la dirección IP real del cliente a través de la cadena de proxies inversos (Cliente -> Vercel -> Cloudflare -> Render LB -> Daphne).
    Prioriza X-SGTP-Client-IP cuando X-SGTP-Proxy-Secret coincide con settings.SGTP_PROXY_SECRET;
    en ausencia de X-SGTP-Client-IP válido, calcula desde la derecha en X-Forwarded-For según settings.AUDITORIA_PROXY_HOPS (por defecto 4).
    Retorna: (ip_resuelta, cadena_cruda, es_confiable)
    """
    remote_addr = request.META.get('REMOTE_ADDR', '127.0.0.1')
    cadena_cruda = (request.META.get('HTTP_X_FORWARDED_FOR', '') or '').strip()
    header_client_ip = (request.META.get('HTTP_X_SGTP_CLIENT_IP', '') or '').strip()
    hops_configurados = max(1, int(getattr(settings, 'AUDITORIA_PROXY_HOPS', 4)))
    proxy_secret = (getattr(settings, 'SGTP_PROXY_SECRET', '') or '').strip()
    header_secret = (request.META.get('HTTP_X_SGTP_PROXY_SECRET', '') or '').strip()

    if not cadena_cruda and not header_client_ip:
        return remote_addr, remote_addr, True

    proxy_autenticado = bool(proxy_secret) and secrets.compare_digest(header_secret, proxy_secret)
    if not proxy_autenticado:
        if (
            getattr(settings, 'DEBUG', False)
            and not proxy_secret
            and remote_addr in ('127.0.0.1', '::1')
            and not header_client_ip
        ):
            partes_xff = [p.strip() for p in cadena_cruda.split(',') if p.strip()]
            if partes_xff and all(_normalizar_ip_valida(p) in ('127.0.0.1', '::1') for p in partes_xff):
                return remote_addr, cadena_cruda or remote_addr, True
        return remote_addr, cadena_cruda or header_client_ip, False

    # Prioridad 1: IP autenticada enviada por el middleware confiable (Vercel)
    ip_validada = _normalizar_ip_valida(header_client_ip)
    if ip_validada:
        return ip_validada, cadena_cruda or ip_validada, True

    # Prioridad 2: Fallback por X-Forwarded-For contando hops desde la derecha
    partes = [p.strip() for p in cadena_cruda.split(',') if p.strip()]
    if not partes:
        return remote_addr, cadena_cruda, False

    if len(partes) >= hops_configurados:
        ip_cliente = partes[-hops_configurados]
        es_confiable = True
    else:
        ip_cliente = partes[0]
        es_confiable = False

    return ip_cliente, cadena_cruda, es_confiable


def sintetizar_dispositivo(user_agent: str) -> str:
    """Extrae un resumen legible de navegador y sistema operativo a partir del User-Agent."""
    if not user_agent:
        return "Desconocido"

    ua = user_agent

    navegador = "Navegador"
    if "Edg/" in ua or "Edge/" in ua:
        navegador = "Edge"
    elif "Chrome/" in ua and "Chromium/" not in ua:
        navegador = "Chrome"
    elif "Firefox/" in ua:
        navegador = "Firefox"
    elif "Safari/" in ua and "Chrome/" not in ua:
        navegador = "Safari"
    elif "Opera/" in ua or "OPR/" in ua:
        navegador = "Opera"

    sistema = "Desconocido"
    if "Windows NT 10.0" in ua:
        sistema = "Windows 10/11"
    elif "Windows NT 6.3" in ua:
        sistema = "Windows 8.1"
    elif "Windows NT 6.1" in ua:
        sistema = "Windows 7"
    elif "Windows" in ua:
        sistema = "Windows"
    elif "Mac OS X" in ua:
        sistema = "macOS"
    elif "Android" in ua:
        sistema = "Android"
    elif "iPhone" in ua or "iPad" in ua:
        sistema = "iOS"
    elif "Linux" in ua:
        sistema = "Linux"

    return f"{navegador} · {sistema}"

