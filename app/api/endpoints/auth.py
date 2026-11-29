"""
Controlador de Endpoints para Autenticación, Cierre de Sesión y Desbloqueos de Emergencia.
"""
import secrets
from django.core import signing
from django.middleware.csrf import get_token
from django.urls import path
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_protect
from django.contrib.auth import login, logout
from rest_framework import status
from rest_framework.views import APIView
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.permissions import AllowAny, IsAuthenticated
from drf_spectacular.utils import extend_schema

from app.schemas.user import (
    LoginSerializer,
    PersonalAuthSerializer,
    DesbloqueoManualSerializer,
    BloqueoManualSerializer,
    EmergencyUnlockSerializer,
)
from app.core.audit_context import resolver_ip_cliente
from app.services.auth_service import AuthenticationService
from app.services.audit_service import AuditService
from app.models.audit import AccionAuditoria, ResultadoAuditoria
from app.models.box import Box, AsignacionesBox, EstadoBox
from app.models.user import RolPersonal


@method_decorator(csrf_protect, name='dispatch')
class LoginView(APIView):
    """
    Endpoint de inicio de sesión hospitalario.
    Evalúa credenciales y lockout temporal por (email + IP), respondiendo siempre 401 uniforme.
    """
    permission_classes = [AllowAny]
    throttle_scope = 'login'
    serializer_class = LoginSerializer

    @extend_schema(request=LoginSerializer, responses={200: PersonalAuthSerializer})
    def post(self, request: Request) -> Response:
        serializer = LoginSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        email = serializer.validated_data['email']
        password = serializer.validated_data['password']
        ip_cliente, _, _ = resolver_ip_cliente(request)

        user, error = AuthenticationService.autenticar_personal(
            email,
            password,
            ip_cliente=ip_cliente,
        )
        if error:
            return Response(
                {
                    "error": "LOGIN_FAILED",
                    "detail": AuthenticationService.LOGIN_UNIFORM_ERROR,
                },
                status=status.HTTP_401_UNAUTHORIZED,
            )

        # Iniciar sesión de Django (cookie HttpOnly; nunca retornar session_key en JSON)
        login(request, user)
        if not request.session.session_key:
            request.session.save()

        return Response({
            "mensaje": "Inicio de sesión exitoso.",
            "usuario": PersonalAuthSerializer(user).data,
        }, status=status.HTTP_200_OK)


class SessionMeView(APIView):
    """
    Permite a un usuario autenticado recuperar su perfil desde la cookie de sesión HttpOnly.
    """
    permission_classes = [IsAuthenticated]

    @extend_schema(request=None, responses={200: PersonalAuthSerializer})
    def get(self, request: Request) -> Response:
        return Response({
            "usuario": PersonalAuthSerializer(request.user).data,
        }, status=status.HTTP_200_OK)


class LogoutView(APIView):
    """Cierre de sesión de usuario y liberación de puestos asistenciales."""
    permission_classes = [IsAuthenticated]

    @extend_schema(request=None, responses={200: dict})
    def post(self, request: Request) -> Response:
        from app.services.triage_service import TriageService
        user = request.user
        if getattr(user, 'rol', None) == RolPersonal.BOX:
            tiene_paciente_en_atencion = (
                Box.objects.filter(personal_actual=user, estado=EstadoBox.EN_ATENCION).exists()
                or AsignacionesBox.objects.filter(personal=user, fecha_hora_final__isnull=True).exists()
            )
            if tiene_paciente_en_atencion:
                return Response(
                    {
                        "error": "PACIENTE_EN_ATENCION",
                        "detail": "No puede cerrar sesión mientras está atendiendo a un paciente en Box. Finalice o cancele la atención actual antes de salir."
                    },
                    status=status.HTTP_400_BAD_REQUEST
                )
        AuditService.registrar_evento(
            accion=AccionAuditoria.LOGOUT,
            usuario=user,
            resultado=ResultadoAuditoria.EXITO,
            descripcion='Cierre voluntario de sesión',
            metadata={'rol': getattr(user, 'rol', '')},
            request=request
        )
        TriageService.liberar_boxes_de_personal(user)
        logout(request)
        return Response({"mensaje": "Sesión finalizada correctamente."}, status=status.HTTP_200_OK)


class DesbloqueoManualView(APIView):
    """
    Desbloquea una cuenta bloqueada por intentos fallidos.
    Exclusivo para roles: Jefa, Admin, Secretaria.
    """
    permission_classes = [IsAuthenticated]
    serializer_class = DesbloqueoManualSerializer

    @extend_schema(request=DesbloqueoManualSerializer, responses={200: PersonalAuthSerializer})
    def post(self, request: Request) -> Response:
        serializer = DesbloqueoManualSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        personal_desbloqueado = AuthenticationService.desbloquear_cuenta(
            id_personal=serializer.validated_data['id_personal'],
            solicitante=request.user
        )

        return Response({
            "mensaje": f"La cuenta de {personal_desbloqueado.email} ha sido desbloqueada exitosamente.",
            "usuario": PersonalAuthSerializer(personal_desbloqueado).data
        }, status=status.HTTP_200_OK)

    @extend_schema(request=DesbloqueoManualSerializer, responses={200: PersonalAuthSerializer})
    def patch(self, request: Request) -> Response:
        return self.post(request)


class BloqueoManualView(APIView):
    """
    Bloquea manualmente una cuenta de personal e invalida su acceso asistencial.
    Exclusivo para roles: Jefa, Admin.
    """
    permission_classes = [IsAuthenticated]
    serializer_class = BloqueoManualSerializer

    @extend_schema(request=BloqueoManualSerializer, responses={200: PersonalAuthSerializer})
    def patch(self, request: Request) -> Response:
        serializer = BloqueoManualSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        personal_bloqueado = AuthenticationService.bloquear_cuenta(
            id_personal=serializer.validated_data['id_personal'],
            solicitante=request.user
        )

        return Response({
            "mensaje": f"La cuenta de {personal_bloqueado.email} ha sido bloqueada exitosamente.",
            "usuario": PersonalAuthSerializer(personal_bloqueado).data
        }, status=status.HTTP_200_OK)

    @extend_schema(request=BloqueoManualSerializer, responses={200: PersonalAuthSerializer})
    def post(self, request: Request) -> Response:
        return self.patch(request)


class EmergencyUnlockView(APIView):
    """
    Endpoint oculto y seguro para autodesbloqueo de emergencia de roles Admin y Jefa
    mediante token criptográfico configurado en .env.
    """
    permission_classes = [AllowAny]
    throttle_scope = 'emergency'
    serializer_class = EmergencyUnlockSerializer

    @extend_schema(request=EmergencyUnlockSerializer)
    def post(self, request: Request) -> Response:
        serializer = EmergencyUnlockSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        ip_cliente, _, _ = resolver_ip_cliente(request)

        AuthenticationService.autodesbloqueo_emergencia(
            email=serializer.validated_data['email'],
            token_emergencia=serializer.validated_data['token_emergencia'],
            ip_cliente=ip_cliente,
        )

        return Response({
            "mensaje": "Autodesbloqueo de emergencia ejecutado correctamente.",
        }, status=status.HTTP_200_OK)


class WsTicketView(APIView):
    """
    Emite un ticket WebSocket efímero firmado (30s, un solo uso en caché)
    para autenticar conexiones WebSocket cross-origin sin exponer cookies o session_key.
    """
    permission_classes = [IsAuthenticated]

    @extend_schema(request=None, responses={200: dict})
    def post(self, request: Request) -> Response:
        ticket = signing.dumps(
            {'uid': request.user.pk, 'n': secrets.token_hex(8)},
            salt='sgtp.ws',
        )
        return Response({'ticket': ticket, 'expires_in': 30}, status=status.HTTP_200_OK)


class CsrfBootstrapView(APIView):
    """
    Inicializa de forma explícita la cookie csrftoken para clientes SPA
    antes de ejecutar la primera mutación POST/PUT/PATCH/DELETE.
    """
    permission_classes = [AllowAny]
    authentication_classes = []

    @extend_schema(request=None, responses={200: dict})
    def get(self, request: Request) -> Response:
        csrf_token = get_token(request)
        return Response({'csrfToken': csrf_token}, status=status.HTTP_200_OK)


class HealthPingView(APIView):
    """
    Endpoint ultraliviano de keep-alive (sin acceso a BD) para evitar
    spin-down por inactividad HTTP en plataformas PaaS (Render).
    """
    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_scope = 'ping'

    @extend_schema(request=None, responses={200: dict})
    def get(self, request: Request) -> Response:
        return Response({"status": "ok"}, status=status.HTTP_200_OK)


app_name = 'auth_endpoints'

urlpatterns = [
    path('login/', LoginView.as_view(), name='login'),
    path('logout/', LogoutView.as_view(), name='logout'),
    path('session/', SessionMeView.as_view(), name='session-me'),
    path('ws-ticket/', WsTicketView.as_view(), name='ws-ticket'),
    path('csrf/', CsrfBootstrapView.as_view(), name='csrf-bootstrap'),
    path('ping/', HealthPingView.as_view(), name='health-ping'),
    path('desbloquear/', DesbloqueoManualView.as_view(), name='desbloqueo-manual'),
    path('bloquear/', BloqueoManualView.as_view(), name='bloqueo-manual'),
    path('emergency-unlock/', EmergencyUnlockView.as_view(), name='emergency-unlock'),
]

__all__ = [
    'LoginView',
    'LogoutView',
    'SessionMeView',
    'WsTicketView',
    'CsrfBootstrapView',
    'HealthPingView',
    'DesbloqueoManualView',
    'BloqueoManualView',
    'EmergencyUnlockView',
    'urlpatterns',
]
