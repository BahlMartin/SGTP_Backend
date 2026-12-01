"""
Tests para estado 'En pausa' de Box y bloqueo de cambio de box/estado durante atención activa.
"""
from django.test import TestCase
from rest_framework import status
from rest_framework.test import APIClient

from app.models.box import AsignacionesBox, Box, EstadoBox
from app.models.patient import Paciente
from app.models.ticket import ClasificacionTriage, EstadoTicket, Ticket
from app.models.user import Personal, RolPersonal


class BoxPauseAndSwitchTestCase(TestCase):
    def setUp(self):
        self.client = APIClient()

        self.admision_user = Personal.objects.create_user(
            email='admision_pause@hospital.local',
            password='Password123!',
            nombre='Carla',
            apellidos='Mendez',
            dni=11223344,
            rol=RolPersonal.ADMISION,
        )

        self.box_user = Personal.objects.create_user(
            email='tecnico_pause@hospital.local',
            password='Password123!',
            nombre='Lucas',
            apellidos='Benitez',
            dni=33445566,
            rol=RolPersonal.BOX,
        )

        self.paciente = Paciente.objects.create(
            dni=12345678,
            obra_social='OSDE',
            num_obra_social='OS-998877',
            nombre='Juan',
            apellidos='Perez',
        )

        self.box1 = Box.objects.create(
            numero=1,
            discapacidad=True,
            estado=EstadoBox.DISPONIBLE,
            personal_actual=self.box_user,
        )
        self.box2 = Box.objects.create(
            numero=2,
            discapacidad=False,
            estado=EstadoBox.DISPONIBLE,
        )

    def test_tecnico_puede_pausar_y_reanudar_box_conservando_personal_actual(self):
        """
        El técnico puede cambiar su box de Disponible -> En pausa -> Disponible
        conservando personal_actual asignado.
        """
        self.client.force_authenticate(user=self.box_user)

        resp_pausa = self.client.patch(
            f'/app/boxes/{self.box1.id}/',
            {'estado': EstadoBox.EN_PAUSA},
            format='json',
        )
        self.assertEqual(resp_pausa.status_code, status.HTTP_200_OK)
        self.assertEqual(resp_pausa.data['estado'], EstadoBox.EN_PAUSA)
        self.assertEqual(resp_pausa.data['personal_actual'], self.box_user.id_personal)

        self.box1.refresh_from_db()
        self.assertEqual(self.box1.estado, EstadoBox.EN_PAUSA)
        self.assertEqual(self.box1.personal_actual, self.box_user)

        resp_disponible = self.client.patch(
            f'/app/boxes/{self.box1.id}/',
            {'estado': EstadoBox.DISPONIBLE},
            format='json',
        )
        self.assertEqual(resp_disponible.status_code, status.HTTP_200_OK)
        self.assertEqual(resp_disponible.data['estado'], EstadoBox.DISPONIBLE)
        self.assertEqual(resp_disponible.data['personal_actual'], self.box_user.id_personal)

        self.box1.refresh_from_db()
        self.assertEqual(self.box1.estado, EstadoBox.DISPONIBLE)
        self.assertEqual(self.box1.personal_actual, self.box_user)

    def test_llamar_siguiente_en_pausa_es_rechazado(self):
        """
        No se puede llamar al siguiente paciente mientras el box esté en 'En pausa'.
        """
        Ticket.objects.create(
            num_totem='T-101',
            paciente=self.paciente,
            personal_admision=self.admision_user,
            clasificacion_triage=ClasificacionTriage.GUARDIA,
            estado=EstadoTicket.PENDIENTE,
        )
        self.box1.estado = EstadoBox.EN_PAUSA
        self.box1.save(update_fields=['estado'])

        self.client.force_authenticate(user=self.box_user)
        resp = self.client.post(f'/app/boxes/{self.box1.id}/llamar-siguiente/')
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            resp.data['detail'],
            'El box está en pausa. Cambie su estado a Disponible para llamar pacientes.',
        )

    def test_tecnico_no_puede_cambiar_de_box_en_atencion(self):
        """
        Un técnico que está en atención activa no puede usar tomar-box para pasar a otro box (400).
        """
        ticket = Ticket.objects.create(
            num_totem='T-102',
            paciente=self.paciente,
            personal_admision=self.admision_user,
            clasificacion_triage=ClasificacionTriage.GUARDIA,
            estado=EstadoTicket.PENDIENTE,
        )

        self.client.force_authenticate(user=self.box_user)
        llamar_resp = self.client.post(f'/app/boxes/{self.box1.id}/llamar-siguiente/')
        self.assertEqual(llamar_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(llamar_resp.data['ticket']['id_ticket'], str(ticket.id_ticket))

        switch_resp = self.client.post(f'/app/boxes/{self.box2.id}/tomar-box/')
        self.assertEqual(switch_resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('detail', switch_resp.data)

        self.box1.refresh_from_db()
        self.box2.refresh_from_db()
        self.assertEqual(self.box1.personal_actual, self.box_user)
        self.assertIsNone(self.box2.personal_actual)

    def test_tecnico_no_puede_cambiar_estado_con_atencion_abierta(self):
        """
        Mientras el box está 'En atencion' y tiene una AsignacionesBox abierta,
        el técnico no puede cambiar su estado a 'En pausa' ni a 'Disponible'.
        """
        ticket = Ticket.objects.create(
            num_totem='T-103',
            paciente=self.paciente,
            personal_admision=self.admision_user,
            clasificacion_triage=ClasificacionTriage.EXTRACCION_CON_TURNO,
            estado=EstadoTicket.EN_ATENCION,
        )
        self.box2.estado = EstadoBox.EN_ATENCION
        self.box2.personal_actual = self.box_user
        self.box2.save(update_fields=['estado', 'personal_actual'])

        AsignacionesBox.objects.create(
            box=self.box2,
            personal=self.box_user,
            ticket=ticket,
        )

        self.client.force_authenticate(user=self.box_user)

        for nuevo_estado in (EstadoBox.EN_PAUSA, EstadoBox.DISPONIBLE):
            resp = self.client.patch(
                f'/app/boxes/{self.box2.id}/',
                {'estado': nuevo_estado},
                format='json',
            )
            self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertEqual(
                resp.data['detail'],
                'No puede cambiar el estado del box mientras tiene un paciente en atención. Finalice o cancele la atención actual primero.',
            )

        self.box2.refresh_from_db()
        self.assertEqual(self.box2.estado, EstadoBox.EN_ATENCION)

    def test_tecnico_no_puede_poner_box_fuera_de_servicio(self):
        """
        Un técnico con rol BOX sigue sin poder poner un box en 'Fuera de servicio' (403).
        """
        self.client.force_authenticate(user=self.box_user)
        resp = self.client.patch(
            f'/app/boxes/{self.box1.id}/',
            {'estado': EstadoBox.FUERA_DE_SERVICIO},
            format='json',
        )
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)

        self.box1.refresh_from_db()
        self.assertEqual(self.box1.estado, EstadoBox.DISPONIBLE)
