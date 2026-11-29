"""
Tests de Throttling global y por scope (Fase 2).
Activa DEFAULT_THROTTLE_CLASSES mediante @override_settings + patch de throttle_classes y limpia caché entre pruebas.
"""
from unittest.mock import patch
from django.conf import settings
from django.core.cache import cache
from django.test import TestCase, override_settings
from rest_framework import status
from rest_framework.test import APIClient
from rest_framework.throttling import AnonRateThrottle, UserRateThrottle, ScopedRateThrottle, SimpleRateThrottle

from app.api.endpoints.auth import LoginView, EmergencyUnlockView, HealthPingView
from app.api.endpoints.monitors import (
    PushSuscribirView,
    TotemUnlockView,
    TtsAdmisionView,
)
from app.api.endpoints.ocr import InterpretarRecortesIAView
from app.api.endpoints.patients import PacienteViewSet
from app.api.endpoints.reception import TurnoRecepcionViewSet
from app.models.user import Personal, RolPersonal
from app.services.monitor_service import MonitorService


THROTTLE_CLASSES = [AnonRateThrottle, UserRateThrottle, ScopedRateThrottle]

THROTTLE_REST_FRAMEWORK = {
    **settings.REST_FRAMEWORK,
    'DEFAULT_THROTTLE_CLASSES': [
        'rest_framework.throttling.AnonRateThrottle',
        'rest_framework.throttling.UserRateThrottle',
        'rest_framework.throttling.ScopedRateThrottle',
    ],
    'DEFAULT_THROTTLE_RATES': {
        'anon': '60/min',
        'user': '300/min',
        'login': '2/min',
        'emergency': '2/min',
        'unlock_pantalla': '2/min',
        'totem': '2/min',
        'push': '2/min',
        'tts': '2/min',
        'busqueda': '2/min',
        'ocr': '2/min',
        'ocr_ia': '2/min',
        'ping': '3/min',
    },
}


@override_settings(REST_FRAMEWORK=THROTTLE_REST_FRAMEWORK)
class ThrottlingTestCase(TestCase):
    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.jefa = Personal.objects.create_user(
            email='jefa_throttle@hospital.local', password='StrongPass123!',
            nombre='Elena', apellidos='Throttle', dni=70111000, rol=RolPersonal.JEFA,
        )
        self.admision = Personal.objects.create_user(
            email='adm_throttle@hospital.local', password='StrongPass123!',
            nombre='Ana', apellidos='Throttle', dni=70111222, rol=RolPersonal.ADMISION,
        )

    def tearDown(self):
        cache.clear()

    def _rates_patch(self):
        rates = THROTTLE_REST_FRAMEWORK['DEFAULT_THROTTLE_RATES']
        return patch.object(SimpleRateThrottle, 'THROTTLE_RATES', rates)

    def test_throttling_login_y_emergency_y_ping(self):
        with (
            self._rates_patch(),
            patch.object(LoginView, 'throttle_classes', THROTTLE_CLASSES),
            patch.object(EmergencyUnlockView, 'throttle_classes', THROTTLE_CLASSES),
            patch.object(HealthPingView, 'throttle_classes', THROTTLE_CLASSES),
        ):
            # login: 2/min -> 3ra petición 429
            for _ in range(2):
                r = self.client.post('/app/auth/login/', {'email': 'x@x.com', 'password': 'bad'}, format='json')
                self.assertEqual(r.status_code, status.HTTP_401_UNAUTHORIZED)
            r3 = self.client.post('/app/auth/login/', {'email': 'x@x.com', 'password': 'bad'}, format='json')
            self.assertEqual(r3.status_code, status.HTTP_429_TOO_MANY_REQUESTS)

            cache.clear()
            # emergency: 2/min -> 3ra petición 429
            for _ in range(2):
                r = self.client.post('/app/auth/emergency-unlock/', {'email': 'x@x.com', 'token_emergencia': 'bad'}, format='json')
                self.assertEqual(r.status_code, status.HTTP_403_FORBIDDEN)
            r3 = self.client.post('/app/auth/emergency-unlock/', {'email': 'x@x.com', 'token_emergencia': 'bad'}, format='json')
            self.assertEqual(r3.status_code, status.HTTP_429_TOO_MANY_REQUESTS)

            cache.clear()
            # ping: 3/min -> 4ta petición 429
            for _ in range(3):
                self.assertEqual(self.client.get('/app/auth/ping/').status_code, status.HTTP_200_OK)
            self.assertEqual(self.client.get('/app/auth/ping/').status_code, status.HTTP_429_TOO_MANY_REQUESTS)

    def test_throttling_unlock_pantalla_totem_push_tts(self):
        self.client.force_authenticate(user=self.jefa)
        cfg_resp = self.client.patch(
            '/app/monitores/admin/config/',
            {'nueva_clave_totem': 'TotemSegura123'},
            format='json',
        )
        self.assertEqual(cfg_resp.status_code, status.HTTP_200_OK)
        self.client.force_authenticate(user=None)

        _, unlock_payload = MonitorService.verificar_clave_totem('TotemSegura123')
        totem_token = unlock_payload['token']

        with (
            self._rates_patch(),
            patch.object(TotemUnlockView, 'throttle_classes', THROTTLE_CLASSES),
            patch.object(TurnoRecepcionViewSet, 'throttle_classes', THROTTLE_CLASSES),
            patch.object(PushSuscribirView, 'throttle_classes', THROTTLE_CLASSES),
            patch.object(TtsAdmisionView, 'throttle_classes', THROTTLE_CLASSES),
        ):
            # unlock_pantalla: 2/min -> 3ra petición 429
            for _ in range(2):
                self.client.post('/app/monitores/totem/desbloquear/', {'clave': 'TotemSegura123'}, format='json')
            r_unlock = self.client.post('/app/monitores/totem/desbloquear/', {'clave': 'TotemSegura123'}, format='json')
            self.assertEqual(r_unlock.status_code, status.HTTP_429_TOO_MANY_REQUESTS)

            cache.clear()
            # totem: 2/min -> 3ra petición 429
            for idx in range(2):
                r = self.client.post(
                    '/app/turnos-recepcion/totem/',
                    {'dni': f'4011122{idx}', 'prefijo': 'Ext'},
                    format='json',
                    HTTP_X_TOTEM_TOKEN=totem_token,
                )
                self.assertEqual(r.status_code, status.HTTP_201_CREATED)
            r3 = self.client.post(
                '/app/turnos-recepcion/totem/',
                {'dni': '40111229', 'prefijo': 'Ext'},
                format='json',
                HTTP_X_TOTEM_TOKEN=totem_token,
            )
            self.assertEqual(r3.status_code, status.HTTP_429_TOO_MANY_REQUESTS)

            cache.clear()
            # push: 2/min -> 3ra petición 429
            sub_payload = {
                'numero_llamado': 'Ext-01',
                'subscription': {
                    'endpoint': 'https://fcm.googleapis.com/fcm/send/abc',
                    'keys': {'p256dh': 'k1', 'auth': 'a1'},
                },
            }
            for _ in range(2):
                self.assertEqual(self.client.post('/app/monitores/push/suscribir/', sub_payload, format='json').status_code, status.HTTP_201_CREATED)
            self.assertEqual(self.client.post('/app/monitores/push/suscribir/', sub_payload, format='json').status_code, status.HTTP_429_TOO_MANY_REQUESTS)

            cache.clear()
            # tts: 2/min -> 3ra petición 429
            with patch('app.services.tts_service.TTSService.generar_audio_admision', return_value=b'ID3fake'):
                for _ in range(2):
                    self.assertEqual(self.client.get('/app/monitores/tts/admision/?turno=Ext-01').status_code, status.HTTP_200_OK)
                self.assertEqual(self.client.get('/app/monitores/tts/admision/?turno=Ext-01').status_code, status.HTTP_429_TOO_MANY_REQUESTS)

    def test_throttling_busqueda_y_ocr_ia(self):
        self.client.force_authenticate(user=self.admision)

        with (
            self._rates_patch(),
            patch.object(PacienteViewSet, 'throttle_classes', THROTTLE_CLASSES),
            patch.object(InterpretarRecortesIAView, 'throttle_classes', THROTTLE_CLASSES),
        ):
            # busqueda: 2/min -> 3ra petición 429
            for _ in range(2):
                self.assertEqual(self.client.get('/app/patients/buscar/?q=4012').status_code, status.HTTP_200_OK)
            self.assertEqual(self.client.get('/app/patients/buscar/?q=4012').status_code, status.HTTP_429_TOO_MANY_REQUESTS)

            cache.clear()
            # ocr_ia: 2/min -> 3ra petición 429
            png_1x1 = 'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII='
            with (
                self.settings(OCR_VISION_ENABLED=True),
                patch('app.services.ocr_service.OCRIntegrationService.interpretar_recortes_seleccionados', return_value=[]),
            ):
                ia_payload = {'recortes': [{'indice': 0, 'imagen_recorte': png_1x1}]}
                for _ in range(2):
                    r = self.client.post('/app/ocr/interpretar-recortes/', ia_payload, format='json')
                    self.assertEqual(r.status_code, status.HTTP_200_OK)
                r3 = self.client.post('/app/ocr/interpretar-recortes/', ia_payload, format='json')
                self.assertEqual(r3.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
