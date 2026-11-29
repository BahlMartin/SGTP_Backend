from datetime import timedelta
import json
import secrets
from unittest.mock import patch

from asgiref.sync import sync_to_async
from channels.layers import get_channel_layer
from channels.testing import WebsocketCommunicator
from django.contrib.sessions.backends.db import SessionStore
from django.contrib.sessions.models import Session
from django.core import signing
from django.core.cache import cache
from django.test import TransactionTestCase
from django.utils import timezone

from app.consumers import BaseHospitalConsumer
from app.models.patient import Paciente
from app.models.ticket import ClasificacionTriage, EstadoTicket, Ticket
from app.models.user import Personal, RolPersonal
from app.services.reception_service import notificar_websocket_recepcion
from app.services.websocket_notifier import notificar_cambio_estado_personal
from my_project.asgi import application

ORIGIN_OK = [(b'origin', b'http://localhost:5173')]


class TestWebSocketAuthAndRBAC(TransactionTestCase):
    def setUp(self):
        cache.clear()

    @sync_to_async
    def _create_users(self):
        return {
            'admin': Personal.objects.create_user(
                email='ws.admin@hospital.local',
                password='Password123!',
                nombre='Admin',
                apellidos='Uno',
                dni='24000001',
                rol=RolPersonal.ADMIN,
                activo=True,
            ),
            'jefa': Personal.objects.create_user(
                email='ws.jefa@hospital.local',
                password='Password123!',
                nombre='Jefa',
                apellidos='Uno',
                dni='24000002',
                rol=RolPersonal.JEFA,
                activo=True,
            ),
            'admision': Personal.objects.create_user(
                email='ws.adm@hospital.local',
                password='Password123!',
                nombre='Adm',
                apellidos='Uno',
                dni='24000003',
                rol=RolPersonal.ADMISION,
                activo=True,
            ),
            'box': Personal.objects.create_user(
                email='ws.box@hospital.local',
                password='Password123!',
                nombre='Box',
                apellidos='Uno',
                dni='24000004',
                rol=RolPersonal.BOX,
                activo=True,
            ),
            'secretaria': Personal.objects.create_user(
                email='ws.sec@hospital.local',
                password='Password123!',
                nombre='Sec',
                apellidos='Uno',
                dni='24000005',
                rol=RolPersonal.SECRETARIA,
                activo=True,
            ),
            'inactivo': Personal.objects.create_user(
                email='ws.inact@hospital.local',
                password='Password123!',
                nombre='Inact',
                apellidos='Uno',
                dni='24000006',
                rol=RolPersonal.ADMISION,
                activo=False,
            ),
        }

    def _make_ticket(self, user: Personal) -> str:
        return signing.dumps({'uid': user.pk, 'n': secrets.token_hex(8)}, salt='sgtp.ws')

    async def test_origin_validator_and_public_consumer(self):
        bad_origin_comm = WebsocketCommunicator(
            application,
            '/ws/monitor-publico/',
            headers=[(b'origin', b'https://evil-preview.vercel.app')],
        )
        connected, _ = await bad_origin_comm.connect()
        self.assertFalse(connected)

        pub_comm = WebsocketCommunicator(application, '/ws/monitor-publico/', headers=ORIGIN_OK)
        connected, _ = await pub_comm.connect()
        self.assertTrue(connected)
        await pub_comm.send_json_to({'type': 'ping', 'timestamp': 1})
        pong = await pub_comm.receive_json_from()
        self.assertEqual(pong['type'], 'pong')
        await pub_comm.disconnect()

    async def test_unauthenticated_timeout_and_no_broadcast_before_auth(self):
        with patch.object(BaseHospitalConsumer, 'AUTH_TIMEOUT_SECONDS', 0.15):
            comm = WebsocketCommunicator(application, '/ws/tickets/', headers=ORIGIN_OK)
            connected, _ = await comm.connect()
            self.assertTrue(connected)

            # Emitir evento al grupo antes de AUTH: no debe llegar al cliente
            channel_layer = get_channel_layer()
            await channel_layer.group_send(
                'sgtp_tickets_live',
                {'type': 'broadcast_event', 'payload': {'event': 'LEAK_TEST', 'dni': '99999999'}},
            )

            msg = await comm.receive_json_from(timeout=2)
            self.assertEqual(msg['type'], 'AUTH_ERROR')
            self.assertNotEqual(msg.get('event'), 'LEAK_TEST')
            close_msg = await comm.receive_output(timeout=2)
            self.assertEqual(close_msg['type'], 'websocket.close')
            self.assertEqual(close_msg['code'], 4001)

    async def test_invalid_expired_and_single_use_tickets(self):
        users = await self._create_users()
        adm = users['admision']

        # 1. Ticket inválido -> 4001
        bad_comm = WebsocketCommunicator(application, '/ws/tickets/', headers=ORIGIN_OK)
        connected, _ = await bad_comm.connect()
        self.assertTrue(connected)
        await bad_comm.send_json_to({'type': 'AUTH', 'ticket': 'tampered.ticket'})
        err = await bad_comm.receive_json_from()
        self.assertEqual(err['type'], 'AUTH_ERROR')
        close_msg = await bad_comm.receive_output(timeout=2)
        self.assertEqual(close_msg['code'], 4001)

        # 2. Ticket expirado (>30s) -> 4001
        with patch('django.core.signing.TimestampSigner.unsign', side_effect=signing.SignatureExpired('expired')):
            exp_comm = WebsocketCommunicator(application, '/ws/tickets/', headers=ORIGIN_OK)
            await exp_comm.connect()
            await exp_comm.send_json_to({'type': 'AUTH', 'ticket': 'any'})
            err_exp = await exp_comm.receive_json_from()
            self.assertEqual(err_exp['type'], 'AUTH_ERROR')
            close_exp = await exp_comm.receive_output(timeout=2)
            self.assertEqual(close_exp['code'], 4001)

        # 3. Ticket de un solo uso: primer uso ok, segundo uso -> 4001
        ticket = self._make_ticket(adm)
        comm1 = WebsocketCommunicator(application, '/ws/tickets/', headers=ORIGIN_OK)
        await comm1.connect()
        await comm1.send_json_to({'type': 'AUTH', 'ticket': ticket})
        ok_msg = await comm1.receive_json_from()
        self.assertEqual(ok_msg['type'], 'AUTH_SUCCESS')
        await comm1.disconnect()

        comm2 = WebsocketCommunicator(application, '/ws/tickets/', headers=ORIGIN_OK)
        await comm2.connect()
        await comm2.send_json_to({'type': 'AUTH', 'ticket': ticket})
        reuse_err = await comm2.receive_json_from()
        self.assertEqual(reuse_err['type'], 'AUTH_ERROR')
        close_reuse = await comm2.receive_output(timeout=2)
        self.assertEqual(close_reuse['code'], 4001)

    async def test_query_string_and_expired_or_inactive_session_cookies_rejected(self):
        users = await self._create_users()

        @sync_to_async
        def _make_sessions():
            s_ok = SessionStore()
            s_ok['_auth_user_id'] = str(users['admision'].pk)
            s_ok.create()

            s_exp = SessionStore()
            s_exp['_auth_user_id'] = str(users['admision'].pk)
            s_exp.create()
            Session.objects.filter(session_key=s_exp.session_key).update(
                expire_date=timezone.now() - timedelta(minutes=5)
            )

            s_inact = SessionStore()
            s_inact['_auth_user_id'] = str(users['inactivo'].pk)
            s_inact.create()
            return s_ok.session_key, s_exp.session_key, s_inact.session_key

        ok_key, exp_key, inact_key = await _make_sessions()

        with patch.object(BaseHospitalConsumer, 'AUTH_TIMEOUT_SECONDS', 0.15):
            # Query string ?token= y ?sessionid= ignorados -> timeout 4001
            qs_comm = WebsocketCommunicator(
                application,
                f'/ws/tickets/?token={ok_key}&sessionid={ok_key}',
                headers=ORIGIN_OK,
            )
            await qs_comm.connect()
            err = await qs_comm.receive_json_from(timeout=2)
            self.assertEqual(err['type'], 'AUTH_ERROR')
            close_qs = await qs_comm.receive_output(timeout=2)
            self.assertEqual(close_qs['code'], 4001)

            # Cookie de sesión vencida -> rechazada -> timeout 4001
            exp_cookie_comm = WebsocketCommunicator(
                application,
                '/ws/tickets/',
                headers=ORIGIN_OK + [(b'cookie', f'sessionid={exp_key}'.encode())],
            )
            await exp_cookie_comm.connect()
            err_exp = await exp_cookie_comm.receive_json_from(timeout=2)
            self.assertEqual(err_exp['type'], 'AUTH_ERROR')
            close_exp = await exp_cookie_comm.receive_output(timeout=2)
            self.assertEqual(close_exp['code'], 4001)

            # Cookie de usuario inactivo -> rechazada -> timeout 4001
            inact_cookie_comm = WebsocketCommunicator(
                application,
                '/ws/tickets/',
                headers=ORIGIN_OK + [(b'cookie', f'sessionid={inact_key}'.encode())],
            )
            await inact_cookie_comm.connect()
            err_inact = await inact_cookie_comm.receive_json_from(timeout=2)
            self.assertEqual(err_inact['type'], 'AUTH_ERROR')
            close_inact = await inact_cookie_comm.receive_output(timeout=2)
            self.assertEqual(close_inact['code'], 4001)

        # Ticket de usuario inactivo -> 4001
        inact_ticket = self._make_ticket(users['inactivo'])
        t_comm = WebsocketCommunicator(application, '/ws/tickets/', headers=ORIGIN_OK)
        await t_comm.connect()
        await t_comm.send_json_to({'type': 'AUTH', 'ticket': inact_ticket})
        t_err = await t_comm.receive_json_from()
        self.assertEqual(t_err['type'], 'AUTH_ERROR')
        close_t = await t_comm.receive_output(timeout=2)
        self.assertEqual(close_t['code'], 4001)

    async def test_role_matrix_4003_and_force_disconnect(self):
        users = await self._create_users()

        allowed_matrix = [
            ('/ws/tickets/', ['admision', 'box', 'jefa', 'admin'], ['secretaria']),
            ('/ws/queue/', ['admision', 'box', 'jefa', 'admin'], ['secretaria']),
            ('/ws/boxes/', ['box', 'jefa', 'admin'], ['admision', 'secretaria']),
            ('/ws/reportes/', ['secretaria', 'jefa', 'admin'], ['admision', 'box']),
            ('/ws/laboratorio/', ['jefa', 'admin'], ['admision', 'box', 'secretaria']),
            ('/ws/monitor-operativo/', ['jefa', 'admin'], ['admision', 'box', 'secretaria']),
            ('/ws/auditoria/', ['jefa', 'admin'], ['admision', 'box', 'secretaria']),
        ]

        for path, allowed_roles, denied_roles in allowed_matrix:
            for role_key in denied_roles:
                comm = WebsocketCommunicator(application, path, headers=ORIGIN_OK)
                connected, _ = await comm.connect()
                self.assertTrue(connected, f"{path} should accept before AUTH")
                await comm.send_json_to({'type': 'AUTH', 'ticket': self._make_ticket(users[role_key])})
                err = await comm.receive_json_from()
                self.assertEqual(err['type'], 'AUTH_ERROR', f"{role_key} on {path}")
                close_msg = await comm.receive_output(timeout=2)
                self.assertEqual(close_msg['code'], 4003, f"{role_key} on {path}")

            for role_key in allowed_roles:
                comm = WebsocketCommunicator(application, path, headers=ORIGIN_OK)
                connected, _ = await comm.connect()
                self.assertTrue(connected)
                await comm.send_json_to({'type': 'AUTH', 'ticket': self._make_ticket(users[role_key])})
                ok = await comm.receive_json_from()
                self.assertEqual(ok['type'], 'AUTH_SUCCESS', f"{role_key} on {path}")
                await comm.disconnect()

        # Desconexión forzada al bloquear usuario
        adm = users['admision']
        comm = WebsocketCommunicator(application, '/ws/tickets/', headers=ORIGIN_OK)
        await comm.connect()
        await comm.send_json_to({'type': 'AUTH', 'ticket': self._make_ticket(adm)})
        self.assertEqual((await comm.receive_json_from())['type'], 'AUTH_SUCCESS')
        channel_layer = get_channel_layer()
        await channel_layer.group_send(f'ws_user_{adm.pk}', {'type': 'force_disconnect', 'code': 4001})
        close_msg = await comm.receive_output(timeout=2)
        self.assertEqual(close_msg['type'], 'websocket.close')
        self.assertEqual(close_msg['code'], 4001)

    async def test_reports_and_lab_live_broadcasts_have_no_phi_or_admin_staff(self):
        users = await self._create_users()
        sec = users['secretaria']
        jefa = users['jefa']
        admin = users['admin']

        sec_comm = WebsocketCommunicator(application, '/ws/reportes/', headers=ORIGIN_OK)
        await sec_comm.connect()
        await sec_comm.send_json_to({'type': 'AUTH', 'ticket': self._make_ticket(sec)})
        self.assertEqual((await sec_comm.receive_json_from())['type'], 'AUTH_SUCCESS')

        lab_comm = WebsocketCommunicator(application, '/ws/laboratorio/', headers=ORIGIN_OK)
        await lab_comm.connect()
        await lab_comm.send_json_to({'type': 'AUTH', 'ticket': self._make_ticket(jefa)})
        self.assertEqual((await lab_comm.receive_json_from())['type'], 'AUTH_SUCCESS')

        @sync_to_async
        def _trigger_events():
            from app.api.endpoints.tickets import notificar_eventos_ticket
            pac = Paciente.objects.create(
                dni=44556677,
                obra_social='OSDE',
                num_obra_social='99112233',
                nombre='PacienteSecreto',
                apellidos='ApellidoSecreto',
            )
            ticket = Ticket.objects.create(
                num_totem='Ext-77',
                personal_admision=users['admision'],
                paciente=pac,
                clasificacion_triage=ClasificacionTriage.EXTRACCION_CON_TURNO,
                estado=EstadoTicket.PENDIENTE,
            )
            notificar_eventos_ticket(ticket)
            notificar_websocket_recepcion(
                'TURNO_CREATED',
                'NEW_TURNO',
                {'dni': '44556677', 'numero_llamado': 'Ext-77'},
            )
            notificar_cambio_estado_personal(admin, accion='BLOQUEADO')
            notificar_cambio_estado_personal(users['admision'], accion='DESBLOQUEADO')
            from app.api.endpoints.boxes import notificar_actualizacion_estudios_laboratorio
            notificar_actualizacion_estudios_laboratorio(ticket=ticket)

        await _trigger_events()

        msgs_reports = []
        for _ in range(3):
            msgs_reports.append(await sec_comm.receive_json_from(timeout=2))

        raw_reports = json.dumps(msgs_reports)
        self.assertNotIn('44556677', raw_reports)
        self.assertNotIn('PacienteSecreto', raw_reports)
        self.assertNotIn('ws.admin@hospital.local', raw_reports)
        self.assertNotIn('ws.adm@hospital.local', raw_reports)
        self.assertEqual(msgs_reports[0]['event'], 'REFRESH_REPORTS')
        self.assertEqual(msgs_reports[1]['event'], 'REFRESH_REPORTS')
        self.assertEqual(msgs_reports[2]['event'], 'STAFF_UPDATED')

        lab_msg = await lab_comm.receive_json_from(timeout=2)
        raw_lab = json.dumps(lab_msg)
        self.assertEqual(lab_msg['event'], 'LAB_STUDIES_UPDATED')
        self.assertNotIn('44556677', raw_lab)
        self.assertNotIn('PacienteSecreto', raw_lab)

        await sec_comm.disconnect()
        await lab_comm.disconnect()
