"""
Tests para limpieza automática de suscripciones Web Push al finalizar/cancelar atención
y rechazo de nuevas suscripciones sobre turnos ya finalizados en la jornada.
"""
from datetime import timedelta
import threading
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from app.models.box import AsignacionesBox, Box, EstadoBox, MotivoCierreBox
from app.models.monitor import SuscripcionPushTurno
from app.models.patient import Paciente
from app.models.ticket import ClasificacionTriage, EstadoTicket, Ticket
from app.models.user import Personal, RolPersonal
from app.services.push_service import PushService


class PushCleanupOnFinishTestCase(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.hoy = timezone.localdate()
        self.ayer = self.hoy - timedelta(days=1)

        self.admision_user = Personal.objects.create_user(
            email='admision_push@hospital.local',
            password='Password123!',
            nombre='Ana',
            apellidos='Admision',
            dni=11112222,
            rol=RolPersonal.ADMISION,
        )
        self.box_user = Personal.objects.create_user(
            email='box_push@hospital.local',
            password='Password123!',
            nombre='Carlos',
            apellidos='Tecnico',
            dni=33334444,
            rol=RolPersonal.BOX,
        )
        self.paciente = Paciente.objects.create(
            dni=40123456,
            obra_social='OSDE',
            num_obra_social='OS-100200',
            nombre='Lucia',
            apellidos='Gomez',
        )
        self.box = Box.objects.create(
            numero=1,
            discapacidad=True,
            estado=EstadoBox.EN_ATENCION,
            personal_actual=self.box_user,
        )

    def _crear_en_atencion(self, num_totem: str = 'Ext-05') -> Ticket:
        ticket = Ticket.objects.create(
            num_totem=num_totem,
            paciente=self.paciente,
            personal_admision=self.admision_user,
            clasificacion_triage=ClasificacionTriage.EXTRACCION_CON_TURNO,
            estado=EstadoTicket.EN_ATENCION,
            box_actual=self.box,
        )
        AsignacionesBox.objects.create(
            box=self.box,
            personal=self.box_user,
            ticket=ticket,
        )
        return ticket

    def test_cerrar_atencion_deletes_all_subscriptions_for_turn_and_keeps_others(self):
        ticket = self._crear_en_atencion('Ext-05')

        # Dos dispositivos distintos suscriptos al turno Ext-05 hoy
        SuscripcionPushTurno.objects.create(
            fecha=self.hoy,
            numero_llamado='Ext-05',
            endpoint='https://fcm.googleapis.com/fcm/send/dev-1',
            p256dh='pub1',
            auth='auth1',
            activa=True,
        )
        SuscripcionPushTurno.objects.create(
            fecha=self.hoy,
            numero_llamado='Ext-05',
            endpoint='https://fcm.googleapis.com/fcm/send/dev-2',
            p256dh='pub2',
            auth='auth2',
            activa=True,
        )
        # Otro turno activo hoy debe quedar intacto
        other_sub = SuscripcionPushTurno.objects.create(
            fecha=self.hoy,
            numero_llamado='Ext-06',
            endpoint='https://fcm.googleapis.com/fcm/send/dev-1',
            p256dh='pub3',
            auth='auth3',
            activa=True,
        )

        self.client.force_authenticate(user=self.box_user)
        resp = self.client.post(
            f'/app/boxes/{self.box.id}/cerrar-atencion/',
            {'motivo_cierre': MotivoCierreBox.FINALIZADO},
            format='json',
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)

        self.assertFalse(
            SuscripcionPushTurno.objects.filter(fecha=self.hoy, numero_llamado='Ext-05').exists()
        )
        self.assertTrue(SuscripcionPushTurno.objects.filter(pk=other_sub.pk).exists())

    def test_cerrar_atencion_purges_previous_day_subscriptions(self):
        self._crear_en_atencion('G-02')

        old_sub = SuscripcionPushTurno.objects.create(
            fecha=self.ayer,
            numero_llamado='G-01',
            endpoint='https://fcm.googleapis.com/fcm/send/old-dev',
            p256dh='oldpub',
            auth='oldauth',
            activa=True,
        )
        current_other = SuscripcionPushTurno.objects.create(
            fecha=self.hoy,
            numero_llamado='G-03',
            endpoint='https://fcm.googleapis.com/fcm/send/today-other',
            p256dh='pubtoday',
            auth='authtoday',
            activa=True,
        )

        self.client.force_authenticate(user=self.box_user)
        resp = self.client.post(
            f'/app/boxes/{self.box.id}/cerrar-atencion/',
            {'motivo_cierre': MotivoCierreBox.FINALIZADO},
            format='json',
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)

        self.assertFalse(SuscripcionPushTurno.objects.filter(pk=old_sub.pk).exists())
        self.assertTrue(SuscripcionPushTurno.objects.filter(pk=current_other.pk).exists())

    def test_cerrar_atencion_cancelado_queues_push_before_deleting_subscriptions(self):
        self._crear_en_atencion('Med-03')
        SuscripcionPushTurno.objects.create(
            fecha=self.hoy,
            numero_llamado='Med-03',
            endpoint='https://fcm.googleapis.com/fcm/send/cancel-dev',
            p256dh='pubc',
            auth='authc',
            activa=True,
        )

        captured_subs = []
        dispatched = threading.Event()

        def fake_enviar_lote(subs, payload_dict, vapid_private_key, vapid_claims):
            captured_subs.extend(subs)
            dispatched.set()

        self.client.force_authenticate(user=self.box_user)
        with patch.object(PushService, 'esta_habilitado', return_value=True), \
             patch.object(PushService, '_enviar_lote', side_effect=fake_enviar_lote):
            resp = self.client.post(
                f'/app/boxes/{self.box.id}/cerrar-atencion/',
                {'motivo_cierre': MotivoCierreBox.CANCELADO, 'observaciones_cierre': 'No respondió'},
                format='json',
            )

        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertTrue(dispatched.wait(timeout=2))
        self.assertEqual(len(captured_subs), 1)
        self.assertEqual(captured_subs[0]['endpoint'], 'https://fcm.googleapis.com/fcm/send/cancel-dev')
        self.assertFalse(
            SuscripcionPushTurno.objects.filter(fecha=self.hoy, numero_llamado='Med-03').exists()
        )

    def test_subscribe_to_finalized_turn_today_returns_400_and_creates_no_row(self):
        Ticket.objects.create(
            num_totem='Ext-10',
            paciente=self.paciente,
            personal_admision=self.admision_user,
            clasificacion_triage=ClasificacionTriage.EXTRACCION_CON_TURNO,
            estado=EstadoTicket.FINALIZADO,
        )

        resp = self.client.post(
            '/app/monitores/push/suscribir/',
            {
                'numero_llamado': 'ext10',
                'subscription': {
                    'endpoint': 'https://fcm.googleapis.com/fcm/send/sub-finalized',
                    'keys': {'p256dh': 'pub10', 'auth': 'auth10'},
                },
            },
            format='json',
        )
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(resp.data['detail'], 'Este turno ya finalizó su atención.')
        self.assertFalse(
            SuscripcionPushTurno.objects.filter(fecha=self.hoy, numero_llamado='Ext-10').exists()
        )

    def test_subscribe_allowed_when_active_ticket_exists_alongside_finalized_same_number(self):
        Ticket.objects.create(
            num_totem='Ext-11',
            paciente=self.paciente,
            personal_admision=self.admision_user,
            clasificacion_triage=ClasificacionTriage.EXTRACCION_CON_TURNO,
            estado=EstadoTicket.FINALIZADO,
        )
        Ticket.objects.create(
            num_totem='Ext-11',
            paciente=self.paciente,
            personal_admision=self.admision_user,
            clasificacion_triage=ClasificacionTriage.EXTRACCION_CON_TURNO,
            estado=EstadoTicket.PENDIENTE,
        )

        resp = self.client.post(
            '/app/monitores/push/suscribir/',
            {
                'numero_llamado': 'Ext-11',
                'subscription': {
                    'endpoint': 'https://fcm.googleapis.com/fcm/send/sub-active',
                    'keys': {'p256dh': 'pub11', 'auth': 'auth11'},
                },
            },
            format='json',
        )
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED)
        self.assertTrue(
            SuscripcionPushTurno.objects.filter(fecha=self.hoy, numero_llamado='Ext-11').exists()
        )

    def test_notificar_turno_purges_previous_day_subscriptions(self):
        old_sub = SuscripcionPushTurno.objects.create(
            fecha=self.ayer,
            numero_llamado='Csl-01',
            endpoint='https://fcm.googleapis.com/fcm/send/old-notify',
            p256dh='oldp',
            auth='olda',
            activa=True,
        )
        with patch.object(PushService, 'esta_habilitado', return_value=True):
            PushService.notificar_turno('Csl-01', 'admision', intentos=1, estado='En Atencion')

        self.assertFalse(SuscripcionPushTurno.objects.filter(pk=old_sub.pk).exists())
