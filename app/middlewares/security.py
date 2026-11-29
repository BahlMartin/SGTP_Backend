"""
Middlewares de seguridad específicos de SGTP:
- ShiftScheduleRestrictionMiddleware: Control estricto de horarios y turnos de personal.
"""
import logging
from datetime import timedelta
from typing import Callable
from django.db.models import F
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.utils import timezone

from app.models.user import RolPersonal, HabilitacionHoraria
from app.models.audit import AccionAuditoria, ResultadoAuditoria

logger = logging.getLogger(__name__)


class ShiftScheduleRestrictionMiddleware:
    """
    Controla el acceso asistencial de acuerdo a la franja horaria asignada al personal.
    Si el personal intenta operar fuera de su turno sin habilitación aprobada,
    se bloquea la petición con HTTP 403 Forbidden.
    """

    EXEMPT_PATHS = [
        '/app/auth/login/',
        '/app/auth/logout/',
        '/app/auth/csrf/',
        '/app/auth/ping/',
        '/app/auth/emergency-unlock/',
        '/app/turnos-recepcion/totem/',
        '/app/monitores/totem/desbloquear/',
        '/app/monitores/totem/estado-acceso/',
        '/app/monitores/publico/',
        '/app/monitores/push/',
        '/app/monitores/box/',
        '/app/monitores/tts/admision/',
        '/app/monitores/tts/box/',
        '/static/',
        '/admin/',
    ]

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        # Permitir rutas públicas de autenticación y kioscos
        if any(request.path.startswith(path) for path in self.EXEMPT_PATHS):
            return self.get_response(request)

        user = getattr(request, 'user', None)

        # Si no está autenticado, pasa a las capas de permisos de DRF
        if not user or not user.is_authenticated:
            return self.get_response(request)

        # Roles exentos de restricción horaria
        if user.rol in [RolPersonal.ADMIN, RolPersonal.JEFA]:
            return self.get_response(request)

        # Para Admision, Box y Secretaria, verificar día laboral y franja horaria
        if user.rol in [RolPersonal.ADMISION, RolPersonal.BOX, RolPersonal.SECRETARIA]:
            now_dt = timezone.localtime(timezone.now())
            now_time = now_dt.time()
            now_date = now_dt.date()
            dia_actual = now_date.weekday()

            # 1. Verificar si está dentro de su turno habitual (incluyendo cruce de medianoche)
            es_dia_laboral = user.dias_laborales.filter(dia_semana=dia_actual).exists()

            dentro_de_turno = False
            if user.inicio_turno and user.fin_turno:
                if user.inicio_turno <= user.fin_turno:
                    # Turno ordinario diurno (ej. 07:00 a 15:00)
                    dentro_de_turno = es_dia_laboral and (user.inicio_turno <= now_time <= user.fin_turno)
                else:
                    # Turno que cruza la medianoche (ej. 22:00 a 06:00)
                    if es_dia_laboral and now_time >= user.inicio_turno:
                        dentro_de_turno = True
                    elif now_time <= user.fin_turno:
                        dia_ayer = (dia_actual - 1) % 7
                        dentro_de_turno = user.dias_laborales.filter(dia_semana=dia_ayer).exists()

            # 2. Si está fuera de su turno regular o no es su día laboral, verificar HabilitacionHoraria activa
            if not dentro_de_turno:
                fecha_ayer = now_date - timedelta(days=1)
                tiene_habilitacion = (
                    HabilitacionHoraria.objects.filter(
                        personal=user,
                        fecha=now_date,
                        activa=True,
                        hora_inicio__lte=now_time,
                        hora_fin__gte=now_time
                    ).exists()
                    or HabilitacionHoraria.objects.filter(
                        personal=user,
                        fecha=fecha_ayer,
                        activa=True,
                        hora_inicio__gt=F('hora_fin'),
                        hora_fin__gte=now_time
                    ).exists()
                )

                if not tiene_habilitacion:
                    from app.services.audit_service import AuditService
                    AuditService.registrar_evento(
                        accion=AccionAuditoria.ACCESO_FUERA_DE_TURNO,
                        usuario=user,
                        resultado=ResultadoAuditoria.DENEGADO,
                        descripcion=f'Acceso bloqueado fuera de turno habitual ({now_time.strftime("%H:%M")})',
                        metadata={
                            'ruta': request.path,
                            'metodo': request.method,
                            'inicio_turno': str(user.inicio_turno) if user.inicio_turno else None,
                            'fin_turno': str(user.fin_turno) if user.fin_turno else None,
                            'dia_laboral': es_dia_laboral,
                        },
                        request=request
                    )
                    return JsonResponse(
                        {
                            "error": "ACCESO_FUERA_DE_TURNO",
                            "detail": (
                                f"Acceso bloqueado: Su usuario ({user.email} - Rol {user.rol}) "
                                f"se encuentra fuera de su franja laboral o día asignado. "
                                "Requiere una habilitación de horario excepcional autorizada por la Jefa de Laboratorio."
                            ),
                            "hora_actual_servidor": str(now_time),
                        },
                        status=403
                    )

        return self.get_response(request)


__all__ = [
    'ShiftScheduleRestrictionMiddleware',
]
