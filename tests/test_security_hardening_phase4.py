"""
Pruebas de Fase 4: Endurecimiento restante (Swagger IsAdminRole, IP proxy secret,
SSRF Web Push, TTS post-normalización y sin ?token=, Reportes allowed domains + error genérico,
validación 400 de parámetros y HMAC de num_obra_social).
"""
from datetime import timedelta
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import make_password
from django.core.exceptions import ValidationError as DjangoValidationError
from django.test import RequestFactory, TestCase, override_settings
from django.utils import timezone
from rest_framework import status
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.test import APIClient

from app.core.audit_context import resolver_ip_cliente
from app.core.validators import validar_rango_fechas
from app.models.monitor import ConfiguracionMonitores, SuscripcionPushTurno
from app.models.patient import Paciente, calcular_hmac_afiliado
from app.models.ticket import EstadoTicket, Ticket
from app.models.user import RolPersonal
from app.services.monitor_service import MonitorService
from app.services.patient_service import PatientService
from app.services.push_service import PushService
from app.services.tts_service import TTSService


Personal = get_user_model()


class SecurityHardeningPhase4Tests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.rf = RequestFactory()
        self.admin = Personal.objects.create_user(
            email='admin.p4@hospital.local',
            password='Password123!',
            nombre='Admin',
            apellidos='FaseCuatro',
            dni='90000001',
            rol=RolPersonal.ADMIN,
        )
        self.jefa = Personal.objects.create_user(
            email='jefa.p4@hospital.local',
            password='Password123!',
            nombre='Jefa',
            apellidos='FaseCuatro',
            dni='90000002',
            rol=RolPersonal.JEFA,
        )
        self.secretaria = Personal.objects.create_user(
            email='sec.p4@hospital.local',
            password='Password123!',
            nombre='Secretaria',
            apellidos='FaseCuatro',
            dni='90000003',
            rol=RolPersonal.SECRETARIA,
        )

    def test_swagger_solo_admin_sin_500_y_sin_redirect_raiz(self):
        # Raíz no redirige a /api/docs/
        resp_root = self.client.get('/')
        self.assertEqual(resp_root.status_code, status.HTTP_404_NOT_FOUND)

        # Anónimo y Jefa denegados en schema/docs
        self.assertIn(self.client.get('/api/schema/').status_code, (401, 403))
        self.client.force_authenticate(user=self.jefa)
        self.assertEqual(self.client.get('/api/schema/').status_code, status.HTTP_403_FORBIDDEN)

        # Verificar permisos de SpectacularSwaggerView directamente (evita bug de template Context.__copy__ en Py 3.14)
        from drf_spectacular.views import SpectacularSwaggerView
        from app.core.permissions import IsAdminRole
        swagger_perms = SpectacularSwaggerView().get_permissions()
        self.assertTrue(any(isinstance(p, IsAdminRole) for p in swagger_perms))

        # Admin accede sin HTTP 500 por falta de is_staff
        self.client.force_authenticate(user=self.admin)
        self.assertEqual(self.client.get('/api/schema/').status_code, status.HTTP_200_OK)

    def test_resolver_ip_cliente_exige_proxy_secret(self):
        with self.settings(SGTP_PROXY_SECRET='secreto-compartido'):
            req_sin_secret = self.rf.get(
                '/app/auth/session/',
                REMOTE_ADDR='198.51.100.10',
                HTTP_X_FORWARDED_FOR='186.128.221.182, 18.230.11.45, 172.71.147.63, 10.198.48.62',
                HTTP_X_SGTP_CLIENT_IP='203.0.113.9',
            )
            ip, _, confiable = resolver_ip_cliente(req_sin_secret)
            self.assertEqual(ip, '198.51.100.10')
            self.assertFalse(confiable)

            req_con_secret = self.rf.get(
                '/app/auth/session/',
                REMOTE_ADDR='10.0.0.5',
                HTTP_X_FORWARDED_FOR='186.128.221.182, 18.230.11.45, 172.71.147.63, 10.198.48.62',
                HTTP_X_SGTP_PROXY_SECRET='secreto-compartido',
            )
            ip_ok, _, confiable_ok = resolver_ip_cliente(req_con_secret)
            self.assertEqual(ip_ok, '186.128.221.182')
            self.assertTrue(confiable_ok)

            req_con_client_ip = self.rf.get(
                '/app/auth/session/',
                REMOTE_ADDR='10.0.0.5',
                HTTP_X_FORWARDED_FOR='186.128.221.182, 18.230.11.45, 172.71.147.63, 10.198.48.62',
                HTTP_X_SGTP_CLIENT_IP='203.0.113.9',
                HTTP_X_SGTP_PROXY_SECRET='secreto-compartido',
            )
            ip_hdr, _, confiable_hdr = resolver_ip_cliente(req_con_client_ip)
            self.assertEqual(ip_hdr, '203.0.113.9')
            self.assertTrue(confiable_hdr)

    def test_web_push_ssrf_allowlist_revalidacion_y_tope(self):
        urls_bloqueadas = [
            'http://fcm.googleapis.com/fcm/send/abc',
            'https://169.254.169.254/latest/meta-data/',
            'https://user:pass@fcm.googleapis.com/fcm/send/abc',
            'https://fcm.googleapis.com:8443/fcm/send/abc',
            'https://evil.attacker.com/push',
        ]
        for url in urls_bloqueadas:
            resp = self.client.post(
                '/app/monitores/push/suscribir/',
                {
                    'numero_llamado': 'ext1',
                    'subscription': {
                        'endpoint': url,
                        'keys': {'p256dh': 'k1', 'auth': 'a1'},
                    },
                },
                format='json',
            )
            self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST, msg=f'No bloqueó {url}')

        # Revalidación en _enviar_uno bloquea endpoint malicioso en BD sin invocar webpush()
        with patch('app.services.push_service.webpush') as mock_wp:
            PushService._enviar_uno(
                {'id': 999, 'endpoint': 'http://127.0.0.1:8000/hook', 'p256dh': 'k', 'auth': 'a'},
                '{}',
                'priv',
                {'sub': 'mailto:test@hospital.local'},
            )
            mock_wp.assert_not_called()

        # Tope por (fecha, numero_llamado)
        for idx in range(PushService.MAX_SUSCRIPCIONES_POR_TURNO):
            resp_ok = self.client.post(
                '/app/monitores/push/suscribir/',
                {
                    'numero_llamado': 'G-05',
                    'subscription': {
                        'endpoint': f'https://fcm.googleapis.com/fcm/send/tok-{idx}',
                        'keys': {'p256dh': 'k1', 'auth': 'a1'},
                    },
                },
                format='json',
            )
            self.assertEqual(resp_ok.status_code, status.HTTP_201_CREATED)

        resp_cap = self.client.post(
            '/app/monitores/push/suscribir/',
            {
                'numero_llamado': 'G-05',
                'subscription': {
                    'endpoint': 'https://fcm.googleapis.com/fcm/send/tok-extra',
                    'keys': {'p256dh': 'k1', 'auth': 'a1'},
                },
            },
            format='json',
        )
        self.assertEqual(resp_cap.status_code, status.HTTP_400_BAD_REQUEST)

    def test_tts_post_normalizacion_y_rechazo_query_token(self):
        with patch.object(TTSService, '_run_async_synthesis', return_value=b'ID3'):
            # ?turno=ext1 normaliza a Ext-01 y pasa regex
            resp_ok = self.client.get('/app/monitores/tts/admision/?turno=ext1')
            self.assertEqual(resp_ok.status_code, status.HTTP_200_OK)

            # Texto arbitrario rechazado con 400
            resp_bad = self.client.get('/app/monitores/tts/admision/?turno=texto_arbitrario')
            self.assertEqual(resp_bad.status_code, status.HTTP_400_BAD_REQUEST)

        # Configurar clave de monitor y obtener token válido
        config = ConfiguracionMonitores.get_solo()
        config.clave_box_hash = make_password('ClaveMonitor2026!')
        config.save(update_fields=['clave_box_hash'])
        token = MonitorService.generar_token_monitor_box(config.token_version)

        # ?token= en query string es rechazado (solo X-Monitor-Token header)
        resp_q = self.client.get(f'/app/monitores/tts/box/?ticket_id=00000000-0000-0000-0000-000000000000&token={token}')
        self.assertEqual(resp_q.status_code, status.HTTP_401_UNAUTHORIZED)

        # UUID inválido con header válido -> 400
        resp_uuid = self.client.get('/app/monitores/tts/box/?ticket_id=no-es-uuid', HTTP_X_MONITOR_TOKEN=token)
        self.assertEqual(resp_uuid.status_code, status.HTTP_400_BAD_REQUEST)

        # Ticket en estado PENDIENTE -> 400
        pac = Paciente.objects.create(
            dni=33112233,
            obra_social='OSDE',
            num_obra_social='112233-00',
            nombre='Juan',
            apellidos='Perez',
        )
        ticket = Ticket.objects.create(
            paciente=pac,
            personal_admision=self.admin,
            num_totem='Ext-01',
            estado=EstadoTicket.PENDIENTE,
        )
        resp_estado = self.client.get(
            f'/app/monitores/tts/box/?ticket_id={ticket.id_ticket}',
            HTTP_X_MONITOR_TOKEN=token,
        )
        self.assertEqual(resp_estado.status_code, status.HTTP_400_BAD_REQUEST)

        # BoxMonitorAccessStatusView no expone intentos_restantes
        resp_status = self.client.get('/app/monitores/box/estado-acceso/')
        self.assertEqual(resp_status.status_code, status.HTTP_200_OK)
        self.assertNotIn('intentos_restantes', resp_status.data)

    @override_settings(REPORT_EMAIL_ALLOWED_DOMAINS=['hospital.local'])
    def test_disparar_envio_reporte_dominios_permitidos_y_error_generico(self):
        self.client.force_authenticate(user=self.secretaria)

        resp_ext = self.client.post(
            '/app/reports/disparar-envio/',
            {'email_destinatario': 'intruso@gmail.com'},
            format='json',
        )
        self.assertEqual(resp_ext.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(resp_ext.data.get('error'), 'DOMINIO_EMAIL_NO_PERMITIDO')

        fake_hist = MagicMock()
        fake_hist.pk = 1
        fake_hist.exitoso = False
        fake_hist.error_detalle = 'SMTP AUTH SECRET PASSWORD LEAK'
        with patch('app.api.endpoints.reports.ReportFacade.enviar_reporte_diario_por_email', return_value=fake_hist), \
             patch('app.api.endpoints.reports.HistorialReporteDiarioSerializer') as mock_ser:
            mock_ser.return_value.data = {'id': 1, 'exitoso': False, 'error_detalle': 'SMTP AUTH SECRET PASSWORD LEAK'}
            resp_err = self.client.post(
                '/app/reports/disparar-envio/',
                {'email_destinatario': 'sec.p4@hospital.local'},
                format='json',
            )
            self.assertEqual(resp_err.status_code, status.HTTP_500_INTERNAL_SERVER_ERROR)
            self.assertNotIn('SMTP AUTH SECRET PASSWORD LEAK', str(resp_err.data))

        # validar_rango_fechas > 90 días -> ValidationError
        hoy = timezone.localdate()
        hace_100 = (hoy - timedelta(days=100)).isoformat()
        with self.assertRaises(DRFValidationError):
            validar_rango_fechas(fecha_desde_raw=hace_100, fecha_hasta_raw=hoy.isoformat())

    def test_parametros_invalidos_retornan_400_y_no_500(self):
        self.client.force_authenticate(user=self.jefa)

        resp_rev = self.client.post(
            '/app/users/habilitaciones-horarias/revocar-lote/',
            {'personal_id': 'abc', 'alcance': 'dia', 'fecha': 'no-fecha'},
            format='json',
        )
        self.assertEqual(resp_rev.status_code, status.HTTP_400_BAD_REQUEST)

        resp_dia = self.client.post(
            '/app/users/habilitaciones-horarias/revocar-lote/',
            {'personal_id': self.jefa.pk, 'alcance': 'dia', 'fecha': 'fecha-invalida'},
            format='json',
        )
        self.assertEqual(resp_dia.status_code, status.HTTP_400_BAD_REQUEST)

        resp_gps = self.client.post(
            '/app/auditoria/ubicacion/',
            {'lat': 123.45, 'lon': -200.0},
            format='json',
        )
        self.assertEqual(resp_gps.status_code, status.HTTP_400_BAD_REQUEST)

        resp_studies = self.client.get('/app/studies/?search=' + ('a' * 150))
        self.assertEqual(resp_studies.status_code, status.HTTP_400_BAD_REQUEST)

    def test_hmac_afiliado_y_conflicto_sin_fuga_de_phi(self):
        p1 = Paciente.objects.create(
            dni=40111222,
            obra_social='OSDE',
            num_obra_social='555666-01',
            nombre='Carlos',
            apellidos='Gomez',
        )
        self.assertEqual(p1.num_obra_social_hmac, calcular_hmac_afiliado('555666-1'))

        # Búsqueda exacta usa HMAC y encuentra por variante sin cero inicial
        res_exact = PatientService.buscar_pacientes('555666-1', scope='all', exact=True)
        self.assertEqual([p.pk for p in res_exact], [p1.pk])

        # Búsqueda parcial (exact=False) sigue funcionando
        res_partial = PatientService.buscar_pacientes('555666', scope='all', exact=False)
        self.assertEqual([p.pk for p in res_partial], [p1.pk])

        # Conflicto de afiliado con otro DNI no revela DNI ni nombre del otro paciente
        with self.assertRaises(DRFValidationError) as ctx:
            PatientService.validar_consistencia_afiliado_y_dni(
                dni=40999888,
                num_obra_social='555666-01',
            )
        msg = str(ctx.exception.detail)
        self.assertNotIn('40111222', msg)
        self.assertNotIn('Carlos', msg)
        self.assertNotIn('Gomez', msg)
