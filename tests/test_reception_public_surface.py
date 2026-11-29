from datetime import timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from app.models.reception import TurnoRecepcion
from app.models.user import Personal, RolPersonal
from app.services.monitor_service import MonitorService
from app.services.reception_service import ReceptionService


def _create_user(email: str, rol: str, dni: str) -> Personal:
    return Personal.objects.create_user(
        email=email,
        password='Password123!',
        nombre='Test',
        apellidos='User',
        dni=dni,
        rol=rol,
        activo=True,
    )


class TestReceptionPublicSurface(TestCase):
    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.jefa = _create_user('jefa.rec@hospital.local', RolPersonal.JEFA, '22000001')
        self.admision = _create_user('adm.rec@hospital.local', RolPersonal.ADMISION, '22000002')
        self.secretaria = _create_user('sec.rec@hospital.local', RolPersonal.SECRETARIA, '22000003')

        self.turno_hoy = ReceptionService.emitir_turno('40111222', 'Ext')
        self.turno_ayer = ReceptionService.emitir_turno('40333444', 'G')
        ayer = timezone.now() - timedelta(days=1)
        TurnoRecepcion.objects.filter(pk=self.turno_ayer.pk).update(created_at=ayer)

    def test_unauthenticated_blocked_on_all_reception_endpoints(self):
        endpoints_get = [
            '/app/turnos-recepcion/',
            f'/app/turnos-recepcion/{self.turno_hoy.id}/',
            '/app/turnos-recepcion/pendientes/',
            '/app/turnos-recepcion/en-atencion/',
        ]
        for url in endpoints_get:
            resp = self.client.get(url)
            self.assertIn(resp.status_code, (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN), url)

        endpoints_post = [
            ('/app/turnos-recepcion/reservar-manual/', {'prefijo': 'Ext', 'numero': 50, 'reservation_token': 'tok1'}),
            ('/app/turnos-recepcion/liberar-reserva-manual/', {'reservation_token': 'tok1'}),
            (f'/app/turnos-recepcion/{self.turno_hoy.id}/llamar/', {}),
            (f'/app/turnos-recepcion/{self.turno_hoy.id}/rellamar/', {}),
            (f'/app/turnos-recepcion/{self.turno_hoy.id}/finalizar/', {}),
            (f'/app/turnos-recepcion/{self.turno_hoy.id}/cancelar/', {'motivo': 'Ausente'}),
        ]
        for url, payload in endpoints_post:
            resp = self.client.post(url, payload, format='json')
            self.assertIn(resp.status_code, (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN), url)

    def test_secretaria_forbidden_on_reception_endpoints(self):
        self.client.force_authenticate(user=self.secretaria)
        self.assertEqual(self.client.get('/app/turnos-recepcion/').status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.get('/app/turnos-recepcion/pendientes/').status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(
            self.client.post(f'/app/turnos-recepcion/{self.turno_hoy.id}/llamar/').status_code,
            status.HTTP_403_FORBIDDEN,
        )

    def test_queryset_scoped_to_today_with_explicit_date_for_jefa(self):
        self.client.force_authenticate(user=self.admision)
        resp_list = self.client.get('/app/turnos-recepcion/')
        self.assertEqual(resp_list.status_code, status.HTTP_200_OK)
        results = resp_list.data.get('results', resp_list.data)
        ids_hoy = {item['id'] for item in results}
        self.assertIn(str(self.turno_hoy.id), ids_hoy)
        self.assertNotIn(str(self.turno_ayer.id), ids_hoy)

        # Retrieve de turno de ayer bloqueado para Admision
        self.assertEqual(
            self.client.get(f'/app/turnos-recepcion/{self.turno_ayer.id}/').status_code,
            status.HTTP_404_NOT_FOUND,
        )

        # Admision no puede evadir el filtro por fecha
        fecha_ayer = timezone.localdate(timezone.now() - timedelta(days=1)).isoformat()
        resp_adm_hist = self.client.get(f'/app/turnos-recepcion/?fecha={fecha_ayer}')
        ids_adm = {item['id'] for item in resp_adm_hist.data.get('results', resp_adm_hist.data)}
        self.assertNotIn(str(self.turno_ayer.id), ids_adm)

        # Jefa sí puede consultar explícitamente por ?fecha=
        self.client.force_authenticate(user=self.jefa)
        resp_jefa_hist = self.client.get(f'/app/turnos-recepcion/?fecha={fecha_ayer}')
        self.assertEqual(resp_jefa_hist.status_code, status.HTTP_200_OK)
        ids_jefa = {item['id'] for item in resp_jefa_hist.data.get('results', resp_jefa_hist.data)}
        self.assertIn(str(self.turno_ayer.id), ids_jefa)

    def test_totem_requires_valid_totem_token_rejects_monitor_box_and_omits_dni(self):
        self.client.force_authenticate(user=self.jefa)
        self.client.patch(
            '/app/monitores/admin/config/',
            {
                'nueva_clave_box': 'BoxClave2026',
                'nueva_clave_totem': 'TotemClave2026',
            },
            format='json',
        )

        self.client.force_authenticate(user=None)
        box_token = self.client.post(
            '/app/monitores/box/desbloquear-pantalla/',
            {'clave': 'BoxClave2026'},
            format='json',
        ).data['token']
        totem_token = self.client.post(
            '/app/monitores/totem/desbloquear/',
            {'clave': 'TotemClave2026'},
            format='json',
        ).data['token']

        # Token de Monitor Box no sirve para Tótem
        resp_wrong_scope = self.client.post(
            '/app/turnos-recepcion/totem/',
            {'dni': '41222333', 'prefijo': 'Ext'},
            format='json',
            HTTP_X_TOTEM_TOKEN=box_token,
        )
        self.assertIn(resp_wrong_scope.status_code, (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN))

        # Token Tótem válido emite turno sin exponer dni
        resp_ok = self.client.post(
            '/app/turnos-recepcion/totem/',
            {'dni': '41222333', 'prefijo': 'Ext'},
            format='json',
            HTTP_X_TOTEM_TOKEN=totem_token,
        )
        self.assertEqual(resp_ok.status_code, status.HTTP_201_CREATED)
        self.assertNotIn('dni', resp_ok.data)
        self.assertNotIn('41222333', str(resp_ok.data))

        # Rotar clave del Tótem invalida el token previo
        self.client.force_authenticate(user=self.jefa)
        self.client.patch(
            '/app/monitores/admin/config/',
            {'nueva_clave_totem': 'NuevaClave2026'},
            format='json',
        )
        self.client.force_authenticate(user=None)
        resp_revoked = self.client.post(
            '/app/turnos-recepcion/totem/',
            {'dni': '41222333', 'prefijo': 'Ext'},
            format='json',
            HTTP_X_TOTEM_TOKEN=totem_token,
        )
        self.assertIn(resp_revoked.status_code, (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN))

    def test_totem_500_does_not_leak_exception_detail(self):
        self.client.force_authenticate(user=self.jefa)
        self.client.patch('/app/monitores/admin/config/', {'nueva_clave_totem': 'TotemClave2026'}, format='json')
        self.client.force_authenticate(user=None)
        totem_token = self.client.post(
            '/app/monitores/totem/desbloquear/',
            {'clave': 'TotemClave2026'},
            format='json',
        ).data['token']

        with patch('app.services.reception_service.ReceptionService.emitir_turno', side_effect=RuntimeError('SECRET_DB_TRACE')):
            resp = self.client.post(
                '/app/turnos-recepcion/totem/',
                {'dni': '41222333', 'prefijo': 'Ext'},
                format='json',
                HTTP_X_TOTEM_TOKEN=totem_token,
            )
        self.assertEqual(resp.status_code, status.HTTP_500_INTERNAL_SERVER_ERROR)
        self.assertNotIn('SECRET_DB_TRACE', str(resp.data))
