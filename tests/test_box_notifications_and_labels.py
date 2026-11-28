"""
Tests de integración para notificaciones persistidas Box -> Admisión,
eventos WebSocket en tiempo real y tracking en BD de etiquetas impresas.
"""
from unittest.mock import patch

from django.test import TestCase
from rest_framework import status
from rest_framework.test import APIClient

from app.models.box import Box, EstadoBox, MotivoCierreBox
from app.models.patient import Paciente
from app.models.studies import Estudios, TipoMuestra
from app.models.ticket import (
    Ticket,
    TicketEstudios,
    NotificacionAdmision,
    EstadoTicket,
    EstadoEstudio,
    OrigenEstudio,
    ClasificacionTriage,
)
from app.models.user import Personal, RolPersonal
from app.services.triage_service import TriageService


class DummyChannelLayer:
    def __init__(self):
        self.sent = []

    async def group_send(self, group, message):
        self.sent.append((group, message))


class BoxNotificationsAndLabelsTestCase(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.admision = Personal.objects.create_user(
            email='admision_notif@hospital.local',
            password='Password123!',
            nombre='Elena',
            apellidos='Castro',
            dni=27111222,
            rol=RolPersonal.ADMISION,
        )
        self.tecnico = Personal.objects.create_user(
            email='tecnico_notif@hospital.local',
            password='Password123!',
            nombre='Lucas',
            apellidos='Benitez',
            matricula='TEC-8811',
            dni=31111222,
            rol=RolPersonal.BOX,
        )
        self.secretaria = Personal.objects.create_user(
            email='sec_notif@hospital.local',
            password='Password123!',
            nombre='Sofia',
            apellidos='Diaz',
            dni=29111222,
            rol=RolPersonal.SECRETARIA,
        )
        self.jefa = Personal.objects.create_user(
            email='jefa_notif@hospital.local',
            password='Password123!',
            nombre='Mariana',
            apellidos='Lopez',
            dni=22111222,
            rol=RolPersonal.JEFA,
        )
        self.paciente = Paciente.objects.create(
            dni=43889635,
            obra_social='OSDE',
            num_obra_social='34567-00',
            nombre='Marcos',
            apellidos='Villalba',
        )
        self.estudio_hemo = Estudios.objects.create(
            codigo_practica='HEM-01',
            nombre='Hemograma Completo',
            tipo_muestra=TipoMuestra.SANGRE,
            activo=True,
        )
        self.estudio_urea = Estudios.objects.create(
            codigo_practica='BIO-02',
            nombre='Urea',
            tipo_muestra=TipoMuestra.SUERO,
            activo=True,
        )
        self.estudio_glucemia = Estudios.objects.create(
            codigo_practica='BIO-01',
            nombre='Glucemia Basal',
            tipo_muestra=TipoMuestra.SUERO,
            activo=True,
        )
        self.box2 = Box.objects.create(
            numero=2,
            discapacidad=False,
            estado=EstadoBox.DISPONIBLE,
        )

    def _crear_ticket_y_llamar(self):
        ticket = Ticket.objects.create(
            num_totem='Ext-07',
            personal_admision=self.admision,
            paciente=self.paciente,
            clasificacion_triage=ClasificacionTriage.EXTRACCION_CON_TURNO,
            estado=EstadoTicket.PENDIENTE,
        )
        te_hemo = TicketEstudios.objects.create(
            ticket=ticket,
            estudio=self.estudio_hemo,
            estado=EstadoEstudio.SOLICITADO,
            origen=OrigenEstudio.ADMISION,
        )
        te_urea = TicketEstudios.objects.create(
            ticket=ticket,
            estudio=self.estudio_urea,
            estado=EstadoEstudio.SOLICITADO,
            origen=OrigenEstudio.ADMISION,
        )
        TriageService.llamar_siguiente_paciente(box_id=self.box2.id, personal=self.tecnico)
        self.box2.refresh_from_db()
        return ticket, te_hemo, te_urea

    def test_modificar_estudios_difiere_notificacion_y_consolida_al_finalizar(self):
        """
        Modificar estudios en Box NO crea NotificacionAdmision ni emite ESTUDIOS_MODIFICADOS de inmediato;
        solo emite TICKET_STUDIES_UPDATED. La notificación consolidada se crea y emite al cerrar con FINALIZADO.
        """
        ticket, te_hemo, te_urea = self._crear_ticket_y_llamar()
        dummy_layer = DummyChannelLayer()

        self.client.force_authenticate(user=self.tecnico)
        with patch('app.api.endpoints.boxes.get_channel_layer', return_value=dummy_layer):
            resp = self.client.post(
                f'/app/boxes/{self.box2.id}/modificar-estudios/',
                {
                    'cancelar_estudios': [{'estudio_id': self.estudio_urea.id, 'motivo': 'No va'}],
                    'agregar_estudios': [{'estudio_id': self.estudio_glucemia.id, 'motivo': 'Orden física'}],
                },
                format='json',
            )

        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertIsNone(resp.data.get('notificacion'))
        self.assertEqual(NotificacionAdmision.objects.filter(ticket=ticket).count(), 0)

        eventos_modificar = {msg['payload']['event'] for _, msg in dummy_layer.sent}
        self.assertNotIn('ESTUDIOS_MODIFICADOS', eventos_modificar)
        self.assertIn('TICKET_STUDIES_UPDATED', eventos_modificar)
        grupos_modificar = {
            grp for grp, msg in dummy_layer.sent if msg['payload']['event'] == 'TICKET_STUDIES_UPDATED'
        }
        self.assertEqual(grupos_modificar, {'sgtp_tickets_live', 'sgtp_monitor_operativo'})

        # Admisión aún no ve notificaciones antes de finalizar
        self.client.force_authenticate(user=self.admision)
        pre_notif_resp = self.client.get('/app/tickets/notificaciones-estudios/')
        self.assertEqual(pre_notif_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(pre_notif_resp.data['unread_count'], 0)
        self.assertEqual(len(pre_notif_resp.data['results']), 0)

        # Finalizar consulta en Box -> crea 1 notificación consolidada y emite ESTUDIOS_MODIFICADOS
        dummy_layer.sent.clear()
        self.client.force_authenticate(user=self.tecnico)
        with patch('app.api.endpoints.boxes.get_channel_layer', return_value=dummy_layer):
            cerrar_resp = self.client.post(
                f'/app/boxes/{self.box2.id}/cerrar-atencion/',
                {'motivo_cierre': MotivoCierreBox.FINALIZADO},
                format='json',
            )

        self.assertEqual(cerrar_resp.status_code, status.HTTP_200_OK)
        self.assertIsNotNone(cerrar_resp.data.get('notificacion'))
        self.assertEqual(NotificacionAdmision.objects.filter(ticket=ticket, leida=False).count(), 1)

        # Verificar WS ESTUDIOS_MODIFICADOS emitido a los 3 grupos esperados
        grupos_estudios = {
            grp for grp, msg in dummy_layer.sent if msg['payload']['event'] == 'ESTUDIOS_MODIFICADOS'
        }
        self.assertEqual(grupos_estudios, {'sgtp_tickets_live', 'sgtp_lab_live', 'sgtp_monitor_operativo'})

        msg_tickets = next(
            msg
            for grp, msg in dummy_layer.sent
            if grp == 'sgtp_tickets_live' and msg['payload']['event'] == 'ESTUDIOS_MODIFICADOS'
        )
        payload = msg_tickets['payload']
        self.assertEqual(payload['event'], 'ESTUDIOS_MODIFICADOS')
        self.assertEqual(payload['data']['paciente_dni'], '43889635')
        self.assertEqual(payload['data']['paciente_nombre'], 'Marcos')
        self.assertEqual(payload['data']['paciente_apellido'], 'Villalba')
        self.assertEqual(payload['data']['box_numero'], 2)
        self.assertEqual(len(payload['data']['cambios']), 2)

        # Verificar endpoint GET /app/tickets/notificaciones-estudios/
        self.client.force_authenticate(user=self.admision)
        notif_resp = self.client.get('/app/tickets/notificaciones-estudios/')
        self.assertEqual(notif_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(notif_resp.data['unread_count'], 1)
        self.assertEqual(len(notif_resp.data['results']), 1)
        notif_item = notif_resp.data['results'][0]
        self.assertEqual(notif_item['num_totem'], 'Ext-07')
        self.assertEqual(notif_item['paciente_dni'], '43889635')
        self.assertEqual(notif_item['paciente_nombre'], 'Marcos')
        self.assertEqual(notif_item['paciente_apellido'], 'Villalba')
        self.assertEqual(len(notif_item['cambios']), 2)
        acciones_por_estudio = {c['estudio_id']: c['accion'] for c in notif_item['cambios']}
        self.assertEqual(acciones_por_estudio[self.estudio_urea.id], 'cancelado')
        self.assertEqual(acciones_por_estudio[self.estudio_glucemia.id], 'agregado')

        # Secretaria no debe poder consultar notificaciones de Admisión
        self.client.force_authenticate(user=self.secretaria)
        forbidden_resp = self.client.get('/app/tickets/notificaciones-estudios/')
        self.assertEqual(forbidden_resp.status_code, status.HTTP_403_FORBIDDEN)

    def test_cancelar_atencion_no_crea_notificacion_ni_emite_estudios_modificados(self):
        """Cancelar la atención (CANCELADO) tras modificar estudios no genera notificación ni emite ESTUDIOS_MODIFICADOS."""
        ticket, _, _ = self._crear_ticket_y_llamar()
        dummy_layer = DummyChannelLayer()

        self.client.force_authenticate(user=self.tecnico)
        self.client.post(
            f'/app/boxes/{self.box2.id}/modificar-estudios/',
            {
                'cancelar_estudios': [{'estudio_id': self.estudio_urea.id, 'motivo': 'Error'}],
                'agregar_estudios': [{'estudio_id': self.estudio_glucemia.id, 'motivo': 'Extra'}],
            },
            format='json',
        )

        with patch('app.api.endpoints.boxes.get_channel_layer', return_value=dummy_layer):
            cerrar_resp = self.client.post(
                f'/app/boxes/{self.box2.id}/cerrar-atencion/',
                {
                    'motivo_cierre': MotivoCierreBox.CANCELADO,
                    'observaciones_cierre': 'Paciente ausente',
                },
                format='json',
            )

        self.assertEqual(cerrar_resp.status_code, status.HTTP_200_OK)
        self.assertIsNone(cerrar_resp.data.get('notificacion'))
        self.assertEqual(NotificacionAdmision.objects.filter(ticket=ticket).count(), 0)
        eventos = [msg['payload']['event'] for _, msg in dummy_layer.sent]
        self.assertNotIn('ESTUDIOS_MODIFICADOS', eventos)

    def test_agregar_y_cancelar_mismo_estudio_en_box_es_cambio_neto_cero(self):
        """Agregar un estudio en Box y cancelarlo antes de FINALIZADO produce cambio neto cero (0 notificaciones)."""
        ticket, _, _ = self._crear_ticket_y_llamar()
        dummy_layer = DummyChannelLayer()

        self.client.force_authenticate(user=self.tecnico)
        resp_add = self.client.post(
            f'/app/boxes/{self.box2.id}/modificar-estudios/',
            {'agregar_estudios': [{'estudio_id': self.estudio_glucemia.id, 'motivo': 'Agregado por error'}]},
            format='json',
        )
        self.assertEqual(resp_add.status_code, status.HTTP_200_OK)

        resp_cancel = self.client.post(
            f'/app/boxes/{self.box2.id}/modificar-estudios/',
            {'cancelar_estudios': [{'estudio_id': self.estudio_glucemia.id, 'motivo': 'No correspondía'}]},
            format='json',
        )
        self.assertEqual(resp_cancel.status_code, status.HTTP_200_OK)

        with patch('app.api.endpoints.boxes.get_channel_layer', return_value=dummy_layer):
            cerrar_resp = self.client.post(
                f'/app/boxes/{self.box2.id}/cerrar-atencion/',
                {'motivo_cierre': MotivoCierreBox.FINALIZADO},
                format='json',
            )

        self.assertEqual(cerrar_resp.status_code, status.HTTP_200_OK)
        self.assertIsNone(cerrar_resp.data.get('notificacion'))
        self.assertEqual(NotificacionAdmision.objects.filter(ticket=ticket).count(), 0)
        eventos = [msg['payload']['event'] for _, msg in dummy_layer.sent]
        self.assertNotIn('ESTUDIOS_MODIFICADOS', eventos)

    def test_marcar_etiquetas_impresas_y_reactivacion_en_box(self):
        """
        1. Impresión inicial marca etiqueta_impresa=True y estado_etiqueta='impresa'.
        2. Modificar estudios en Box y finalizar consulta genera la notificación consolidada.
        3. Marcar etiqueta impresa del agregado auto-marca leída la notificación y emite WS.
        4. Reactivar un estudio previamente impreso y cancelado resetea etiqueta_impresa=False.
        """
        ticket, te_hemo, te_urea = self._crear_ticket_y_llamar()
        dummy_layer = DummyChannelLayer()

        # 1. Admisión imprime Hemograma y Urea
        self.client.force_authenticate(user=self.admision)
        with patch('app.api.endpoints.tickets.get_channel_layer', return_value=dummy_layer):
            print_resp = self.client.post(
                f'/app/tickets/{ticket.id_ticket}/marcar-etiquetas-impresas/',
                {'study_ids': [te_hemo.id, te_urea.id]},
                format='json',
            )
        self.assertEqual(print_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(set(print_resp.data['marked_study_ids']), {te_hemo.id, te_urea.id})
        estudios_map = {e['id']: e for e in print_resp.data['ticket']['estudios']}
        self.assertTrue(estudios_map[te_hemo.id]['etiqueta_impresa'])
        self.assertEqual(estudios_map[te_hemo.id]['estado_etiqueta'], 'impresa')

        # 2. Box cancela Urea, agrega Glucemia y finaliza la consulta para emitir la notificación consolidada
        self.client.force_authenticate(user=self.tecnico)
        mod_resp = self.client.post(
            f'/app/boxes/{self.box2.id}/modificar-estudios/',
            {
                'cancelar_estudios': [{'estudio_id': self.estudio_urea.id, 'motivo': 'Cancelado'}],
                'agregar_estudios': [{'estudio_id': self.estudio_glucemia.id, 'motivo': 'Faltaba'}],
            },
            format='json',
        )
        self.assertEqual(mod_resp.status_code, status.HTTP_200_OK)
        self.assertIsNone(mod_resp.data.get('notificacion'))
        estudios_mod_map = {e['estudio']: e for e in mod_resp.data['ticket']['estudios']}
        self.assertEqual(estudios_mod_map[self.estudio_urea.id]['estado_etiqueta'], 'cancelado_box')
        self.assertEqual(estudios_mod_map[self.estudio_glucemia.id]['estado_etiqueta'], 'agregado_box')
        self.assertFalse(estudios_mod_map[self.estudio_glucemia.id]['etiqueta_impresa'])
        te_gluc_id = estudios_mod_map[self.estudio_glucemia.id]['id']

        cerrar_resp = self.client.post(
            f'/app/boxes/{self.box2.id}/cerrar-atencion/',
            {'motivo_cierre': MotivoCierreBox.FINALIZADO},
            format='json',
        )
        self.assertEqual(cerrar_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(NotificacionAdmision.objects.filter(ticket=ticket, leida=False).count(), 1)

        # 3. Admisión imprime la etiqueta de Glucemia -> auto-marca notificación como leída
        dummy_layer.sent.clear()
        self.client.force_authenticate(user=self.admision)
        with patch('app.api.endpoints.tickets.get_channel_layer', return_value=dummy_layer):
            print_new_resp = self.client.post(
                f'/app/tickets/{ticket.id_ticket}/marcar-etiquetas-impresas/',
                {'study_ids': [te_gluc_id]},
                format='json',
            )
        self.assertEqual(print_new_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(len(print_new_resp.data['notifications_marked_read']), 1)
        self.assertEqual(NotificacionAdmision.objects.filter(ticket=ticket, leida=False).count(), 0)

        events_sent = [msg['payload']['event'] for _, msg in dummy_layer.sent]
        self.assertIn('TICKET_LABELS_PRINTED', events_sent)
        self.assertIn('NOTIFICATION_READ', events_sent)

        # 4. En un nuevo llamado en Box, si Box cancela y luego reactiva un estudio ya impreso,
        # su etiqueta_impresa debe resetearse a False
        ticket2, te2_hemo, te2_urea = self._crear_ticket_y_llamar()
        self.client.force_authenticate(user=self.admision)
        self.client.post(
            f'/app/tickets/{ticket2.id_ticket}/marcar-etiquetas-impresas/',
            {'study_ids': [te2_hemo.id, te2_urea.id]},
            format='json',
        )
        self.client.force_authenticate(user=self.tecnico)
        self.client.post(
            f'/app/boxes/{self.box2.id}/modificar-estudios/',
            {'cancelar_estudios': [{'estudio_id': self.estudio_urea.id, 'motivo': 'Duda'}]},
            format='json',
        )
        react_resp = self.client.post(
            f'/app/boxes/{self.box2.id}/modificar-estudios/',
            {'agregar_estudios': [{'estudio_id': self.estudio_urea.id, 'motivo': 'Sí correspondía'}]},
            format='json',
        )
        self.assertEqual(react_resp.status_code, status.HTTP_200_OK)
        te2_urea.refresh_from_db()
        self.assertEqual(te2_urea.estado, EstadoEstudio.SOLICITADO)
        self.assertFalse(te2_urea.etiqueta_impresa)
        self.assertIsNone(te2_urea.etiqueta_impresa_at)

    def test_marcar_todas_notificaciones_leidas_y_eventos_ws_ciclo_vida(self):
        """Valida marcar-todas-leidas y emisión de TICKET_UPDATED en llamar, cerrar y update."""
        ticket, _, _ = self._crear_ticket_y_llamar()
        NotificacionAdmision.objects.create(
            ticket=ticket,
            box_numero=2,
            actor=self.tecnico,
            cambios=[{'accion': 'agregado', 'estudio_id': self.estudio_glucemia.id, 'estudio_nombre': 'Glucemia Basal', 'motivo': 'Test'}],
        )

        dummy_layer = DummyChannelLayer()
        self.client.force_authenticate(user=self.admision)
        with patch('app.api.endpoints.tickets.get_channel_layer', return_value=dummy_layer):
            resp = self.client.post('/app/tickets/notificaciones-estudios/marcar-todas-leidas/')
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(resp.data['marked_count'], 1)
        self.assertEqual(NotificacionAdmision.objects.filter(leida=False).count(), 0)
        self.assertTrue(any(msg['payload']['event'] == 'NOTIFICATIONS_ALL_READ' for _, msg in dummy_layer.sent))

        # Cerrar atención en box debe emitir TICKET_UPDATED a sgtp_tickets_live y sgtp_queue_live
        dummy_layer.sent.clear()
        self.client.force_authenticate(user=self.tecnico)
        with patch('app.api.endpoints.boxes.get_channel_layer', return_value=dummy_layer):
            cerrar_resp = self.client.post(
                f'/app/boxes/{self.box2.id}/cerrar-atencion/',
                {'motivo_cierre': MotivoCierreBox.FINALIZADO},
                format='json',
            )
        self.assertEqual(cerrar_resp.status_code, status.HTTP_200_OK)
        grupos_cerrar = [grp for grp, msg in dummy_layer.sent if msg['payload']['event'] == 'TICKET_UPDATED']
        self.assertIn('sgtp_tickets_live', grupos_cerrar)
        self.assertIn('sgtp_queue_live', grupos_cerrar)

        # Jefa edita ticket -> emite TICKET_UPDATED a sgtp_tickets_live
        dummy_layer.sent.clear()
        self.client.force_authenticate(user=self.jefa)
        with patch('app.api.endpoints.tickets.get_channel_layer', return_value=dummy_layer):
            upd_resp = self.client.patch(
                f'/app/tickets/{ticket.id_ticket}/',
                {'clasificacion_triage': ClasificacionTriage.GUARDIA},
                format='json',
            )
        self.assertEqual(upd_resp.status_code, status.HTTP_200_OK)
        self.assertTrue(
            any(grp == 'sgtp_tickets_live' and msg['payload']['event'] == 'TICKET_UPDATED' for grp, msg in dummy_layer.sent)
        )
