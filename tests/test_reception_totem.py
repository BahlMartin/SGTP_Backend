from django.core.cache import cache
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework import status
from django.test import TestCase

from app.models.monitor import ConfiguracionMonitores
from app.models.reception import TurnoRecepcion, EstadoTurnoRecepcion
from app.models.user import Personal, RolPersonal
from app.services.reception_service import ReceptionService


class TestReceptionTotem(TestCase):
    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.jefa = Personal.objects.create_user(
            email='jefa.totem@hospital.local',
            password='Password123!',
            nombre='Laura',
            apellidos='Jefa',
            dni='21000001',
            rol=RolPersonal.JEFA,
            activo=True,
        )

    def test_emitir_turno_secuencial_diario(self):
        """Verifica que los números de llamado se generen secuencialmente por prefijo."""
        t1 = ReceptionService.emitir_turno('38472910', 'Ext')
        self.assertEqual(t1.numero_llamado, 'Ext-01')
        self.assertEqual(t1.categoria_label, 'Extracción')
        self.assertEqual(t1.estado, EstadoTurnoRecepcion.PENDIENTE)

        t2 = ReceptionService.emitir_turno('38472911', 'Ext')
        self.assertEqual(t2.numero_llamado, 'Ext-02')

        # Prefijo diferente inicia su propia secuencia
        t3 = ReceptionService.emitir_turno('38472912', 'G')
        self.assertEqual(t3.numero_llamado, 'G-01')

    def test_totem_endpoint_con_token_y_sin_dni(self):
        """El endpoint del tótem exige X-Totem-Token válido y nunca expone dni en respuesta."""
        # Sin token -> rechazado
        resp_unauth = self.client.post('/app/turnos-recepcion/totem/', {
            'dni': '39111222',
            'prefijo': 'Med'
        }, format='json')
        self.assertIn(resp_unauth.status_code, (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN))

        # Jefatura configura clave del Tótem (min 8 chars) y el kiosco obtiene token
        self.client.force_authenticate(user=self.jefa)
        cfg_resp = self.client.patch(
            '/app/monitores/admin/config/',
            {'nueva_clave_totem': 'TotemClave2026'},
            format='json',
        )
        self.assertEqual(cfg_resp.status_code, status.HTTP_200_OK)
        self.assertTrue(cfg_resp.data['clave_totem_configurada'])

        self.client.force_authenticate(user=None)
        unlock_resp = self.client.post(
            '/app/monitores/totem/desbloquear/',
            {'clave': 'TotemClave2026'},
            format='json',
        )
        self.assertEqual(unlock_resp.status_code, status.HTTP_200_OK)
        totem_token = unlock_resp.data['token']

        response = self.client.post(
            '/app/turnos-recepcion/totem/',
            {'dni': '39111222', 'prefijo': 'Med'},
            format='json',
            HTTP_X_TOTEM_TOKEN=totem_token,
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data['numero_llamado'], 'Med-01')
        self.assertNotIn('dni', response.data)
        self.assertNotIn('39111222', str(response.data))

    def test_llamar_y_cancelar_turno(self):
        """Verifica los estados de convocatoria y cancelación."""
        turno = ReceptionService.emitir_turno('40123456', 'Csl')
        
        # Llamar paciente
        turno_llamado = ReceptionService.llamar_turno(turno.id)
        self.assertEqual(turno_llamado.estado, EstadoTurnoRecepcion.EN_ATENCION)

        # Cancelar paciente
        turno_cancelado = ReceptionService.cancelar_turno(turno.id, motivo='No respondió')
        self.assertEqual(turno_cancelado.estado, EstadoTurnoRecepcion.CANCELADO)
        self.assertEqual(turno_cancelado.motivo_cancelacion, 'No respondió')
