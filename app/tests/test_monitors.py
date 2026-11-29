import base64
from datetime import timedelta
import json
import os
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from channels.testing import WebsocketCommunicator
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.management import call_command
from django.db import connection
from django.test import TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from pywebpush import WebPushException
from rest_framework import status
from rest_framework.test import APIClient

from app.consumers import MonitorBoxConsumer, MonitorPublicoConsumer
from app.models.audit import AccionAuditoria, EventoAuditoria
from app.models.box import Box, EstadoBox, MotivoCierreBox
from app.models.monitor import (
    ConfiguracionMonitores,
    FormatoNombreBox,
    SuscripcionPushTurno,
)
from app.models.patient import Paciente
from app.models.reception import EstadoTurnoRecepcion, TurnoRecepcion
from app.models.studies import Estudios
from app.models.ticket import ClasificacionTriage, EstadoTicket, Ticket, TicketEstudios
from app.models.user import Personal, RolPersonal
from app.services.monitor_service import MonitorService
from app.services.push_service import PushService
from app.services.reception_service import ReceptionService
from app.services.triage_service import TriageService
from app.services.tts_service import TTSService
from my_project.asgi import application


def _crear_personal(email: str, rol: str, dni: int, nombre: str = 'Test', apellidos: str = 'User') -> Personal:
    user = Personal.objects.create_user(
        email=email,
        password='Password123!',
        nombre=nombre,
        apellidos=apellidos,
        dni=dni,
        rol=rol,
        activo=True,
    )
    return user


class TestMonitorServicesAndHelpers(TestCase):
    def test_normalizar_numero_llamado(self):
        self.assertEqual(MonitorService.normalizar_numero_llamado('ext1'), 'Ext-01')
        self.assertEqual(MonitorService.normalizar_numero_llamado('EXT 01'), 'Ext-01')
        self.assertEqual(MonitorService.normalizar_numero_llamado('ext-1'), 'Ext-01')
        self.assertEqual(MonitorService.normalizar_numero_llamado('g2'), 'G-02')
        self.assertEqual(MonitorService.normalizar_numero_llamado('med3'), 'Med-03')
        self.assertEqual(MonitorService.normalizar_numero_llamado('csl12'), 'Csl-12')

    def test_formatear_nombre_paciente(self):
        pac = SimpleNamespace(nombre='María Elena', apellidos='González Pérez')
        self.assertEqual(
            MonitorService.formatear_nombre_paciente(pac, FormatoNombreBox.NOMBRE_APELLIDO),
            'María Elena González Pérez',
        )
        self.assertEqual(
            MonitorService.formatear_nombre_paciente(pac, FormatoNombreBox.NOMBRE_INICIAL),
            'María Elena G.',
        )
        self.assertEqual(
            MonitorService.formatear_nombre_paciente(pac, FormatoNombreBox.SOLO_NOMBRE),
            'María Elena',
        )

    def test_tts_formatting_speed_and_lru_cache(self):
        self.assertEqual(TTSService.formatear_turno_hablado('Ext-01'), 'Extracción 1')
        self.assertEqual(TTSService.formatear_turno_hablado('G-02'), 'Guardia 2')
        self.assertEqual(TTSService.formatear_turno_hablado('Med-03'), 'Médicos 3')
        self.assertEqual(TTSService.formatear_turno_hablado('Csl-04'), 'Consulta 4')

        self.assertEqual(TTSService.velocidad_a_rate(1.0), '+0%')
        self.assertEqual(TTSService.velocidad_a_rate(1.10), '+10%')
        self.assertEqual(TTSService.velocidad_a_rate(0.90), '-10%')

        self.assertEqual(
            TTSService.construir_texto_admision('Ext-01', 1),
            'Turno Extracción 1, acercarse a admisión',
        )
        self.assertEqual(
            TTSService.construir_texto_admision('Ext-01', 2),
            'Segundo llamado. Turno Extracción 1, acercarse a admisión',
        )
        self.assertEqual(
            TTSService.construir_texto_admision('Ext-01', 3),
            'Último llamado. Turno Extracción 1, acercarse a admisión',
        )
        self.assertEqual(
            TTSService.construir_texto_box('María G.', 'Med-03', 2, 2),
            'Segundo llamado. María G., turno Médicos 3, pasar al box 2',
        )

        # Verificar LRU cache acotada a 60 ítems
        TTSService.limpiar_cache()
        with patch.object(TTSService, '_run_async_synthesis', return_value=b'FAKE_MP3') as mock_synth:
            for idx in range(65):
                TTSService.sintetizar(f'Mensaje {idx}', 'es-AR-ElenaNeural', 1.0)
            self.assertEqual(len(TTSService._cache), TTSService.MAX_CACHE_ITEMS)
            self.assertEqual(mock_synth.call_count, 65)

            # Hit de cache para el último ítem no debe volver a invocar síntesis
            TTSService.sintetizar('Mensaje 64', 'es-AR-ElenaNeural', 1.0)
            self.assertEqual(mock_synth.call_count, 65)
        TTSService.limpiar_cache()

    @override_settings(MONITOR_BOX_DEFAULT_PASSCODE='4321')
    def test_singleton_hashes_default_passcode(self):
        ConfiguracionMonitores.objects.all().delete()
        cfg = ConfiguracionMonitores.get_solo()
        self.assertTrue(cfg.clave_box_hash)
        self.assertNotEqual(cfg.clave_box_hash, '4321')
        status_code, data = MonitorService.verificar_clave_box('4321')
        self.assertEqual(status_code, 200)
        self.assertTrue(data['ok'])
        self.assertTrue(MonitorService.validar_token_monitor_box(data['token']))


class TestRecallsAndMonitorsAPI(TestCase):
    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.jefa = _crear_personal('jefa.mon@hospital.local', RolPersonal.JEFA, 20000001, 'Laura', 'Jefa')
        self.tecnico = _crear_personal('box.mon@hospital.local', RolPersonal.BOX, 20000002, 'Carlos', 'Tecnico')
        self.admision = _crear_personal('adm.mon@hospital.local', RolPersonal.ADMISION, 20000003, 'Ana', 'Admision')

        self.box1 = Box.objects.create(numero=1, estado=EstadoBox.DISPONIBLE, activo=True, discapacidad=True)
        self.box2 = Box.objects.create(numero=2, estado=EstadoBox.DISPONIBLE, activo=True, discapacidad=False)
        self.box3 = Box.objects.create(numero=3, estado=EstadoBox.DISPONIBLE, activo=True, discapacidad=False)

        self.estudio = Estudios.objects.create(nombre='Hemograma', codigo_practica='HEM01', activo=True)
        self.paciente = Paciente.objects.create(
            dni=33445566,
            obra_social='OSDE',
            num_obra_social='99887766',
            nombre='Valentina',
            apellidos='Sarmiento',
        )

    def _crear_ticket(self, num_totem: str, triage: str = ClasificacionTriage.EXTRACCION_CON_TURNO) -> Ticket:
        ticket = Ticket.objects.create(
            num_totem=num_totem,
            personal_admision=self.admision,
            paciente=self.paciente,
            clasificacion_triage=triage,
            estado=EstadoTicket.PENDIENTE,
        )
        TicketEstudios.objects.create(ticket=ticket, estudio=self.estudio)
        return ticket

    def test_reception_recall_flow_cooldown_and_max_limit(self):
        turno = ReceptionService.emitir_turno('33445566', 'Ext')
        self.client.force_authenticate(user=self.admision)
        # Rellamar en Pendiente debe fallar (400)
        resp_pend = self.client.post(f'/app/turnos-recepcion/{turno.id}/rellamar/')
        self.assertEqual(resp_pend.status_code, status.HTTP_400_BAD_REQUEST)

        # Llamado inicial (1/3)
        resp_call = self.client.post(f'/app/turnos-recepcion/{turno.id}/llamar/')
        self.assertEqual(resp_call.status_code, status.HTTP_200_OK)
        self.assertEqual(resp_call.data['intentos_llamado'], 1)
        self.assertIsNotNone(resp_call.data['ultimo_llamado_at'])

        # Cooldown activo (<5s) -> 429
        resp_cool = self.client.post(f'/app/turnos-recepcion/{turno.id}/rellamar/')
        self.assertEqual(resp_cool.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertEqual(resp_cool.data['code'], 'cooldown_active')

        # Simular paso de 6 segundos -> intento 2/3
        TurnoRecepcion.objects.filter(pk=turno.pk).update(
            ultimo_llamado_at=timezone.now() - timedelta(seconds=6)
        )
        with self.captureOnCommitCallbacks(execute=True):
            resp_r2 = self.client.post(f'/app/turnos-recepcion/{turno.id}/rellamar/')
        self.assertEqual(resp_r2.status_code, status.HTTP_200_OK)
        self.assertEqual(resp_r2.data['intentos_llamado'], 2)

        # Simular paso de 6 segundos -> intento 3/3
        TurnoRecepcion.objects.filter(pk=turno.pk).update(
            ultimo_llamado_at=timezone.now() - timedelta(seconds=6)
        )
        with self.captureOnCommitCallbacks(execute=True):
            resp_r3 = self.client.post(f'/app/turnos-recepcion/{turno.id}/rellamar/')
        self.assertEqual(resp_r3.status_code, status.HTTP_200_OK)
        self.assertEqual(resp_r3.data['intentos_llamado'], 3)

        # 4to intento -> 400 max_recalls_reached
        TurnoRecepcion.objects.filter(pk=turno.pk).update(
            ultimo_llamado_at=timezone.now() - timedelta(seconds=6)
        )
        resp_r4 = self.client.post(f'/app/turnos-recepcion/{turno.id}/rellamar/')
        self.assertEqual(resp_r4.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(resp_r4.data['code'], 'max_recalls_reached')

        self.assertEqual(
            EventoAuditoria.objects.filter(accion=AccionAuditoria.TURNO_RELLAMADO).count(),
            2,
        )

    def test_box_recall_flow_cooldown_max_limit_and_rbac(self):
        ticket = self._crear_ticket('Ext-05')

        # Admision no tiene permiso sobre box rellamar
        self.client.force_authenticate(user=self.admision)
        resp_forbidden = self.client.post(f'/app/boxes/{self.box2.id}/rellamar/')
        self.assertEqual(resp_forbidden.status_code, status.HTTP_403_FORBIDDEN)

        self.client.force_authenticate(user=self.tecnico)
        self.client.post(f'/app/boxes/{self.box2.id}/tomar-box/')
        resp_call = self.client.post(f'/app/boxes/{self.box2.id}/llamar-siguiente/')
        self.assertEqual(resp_call.status_code, status.HTTP_200_OK)
        self.assertEqual(resp_call.data['ticket']['intentos_llamado'], 1)
        self.assertIsNotNone(resp_call.data['ticket']['ultimo_llamado_at'])

        # Verificar BoxSerializer.paciente_actual_detalle expone intentos_llamado
        resp_box = self.client.get(f'/app/boxes/{self.box2.id}/')
        self.assertEqual(resp_box.data['paciente_actual_detalle']['intentos_llamado'], 1)

        # Cooldown -> 429
        resp_cool = self.client.post(f'/app/boxes/{self.box2.id}/rellamar/')
        self.assertEqual(resp_cool.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertEqual(resp_cool.data['code'], 'cooldown_active')

        # Intento 2/3
        Ticket.objects.filter(pk=ticket.pk).update(ultimo_llamado_at=timezone.now() - timedelta(seconds=6))
        with self.captureOnCommitCallbacks(execute=True):
            resp_r2 = self.client.post(f'/app/boxes/{self.box2.id}/rellamar/')
        self.assertEqual(resp_r2.status_code, status.HTTP_200_OK)
        self.assertEqual(resp_r2.data['ticket']['intentos_llamado'], 2)

        # Intento 3/3
        Ticket.objects.filter(pk=ticket.pk).update(ultimo_llamado_at=timezone.now() - timedelta(seconds=6))
        with self.captureOnCommitCallbacks(execute=True):
            resp_r3 = self.client.post(f'/app/boxes/{self.box2.id}/rellamar/')
        self.assertEqual(resp_r3.status_code, status.HTTP_200_OK)
        self.assertEqual(resp_r3.data['ticket']['intentos_llamado'], 3)

        # 4to intento -> 400
        Ticket.objects.filter(pk=ticket.pk).update(ultimo_llamado_at=timezone.now() - timedelta(seconds=6))
        resp_r4 = self.client.post(f'/app/boxes/{self.box2.id}/rellamar/')
        self.assertEqual(resp_r4.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(resp_r4.data['code'], 'max_recalls_reached')

        self.assertEqual(
            EventoAuditoria.objects.filter(accion=AccionAuditoria.PACIENTE_RELLAMADO).count(),
            2,
        )

    def test_passcode_lockout_jefa_unlock_and_token_revocation(self):
        # Sin clave configurada -> 400
        resp_no_cfg = self.client.post('/app/monitores/box/desbloquear-pantalla/', {'clave': '12345678'}, format='json')
        self.assertEqual(resp_no_cfg.status_code, status.HTTP_400_BAD_REQUEST)

        # Staff no Jefa no puede configurar ni restituir
        self.client.force_authenticate(user=self.tecnico)
        self.assertEqual(self.client.get('/app/monitores/admin/config/').status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.post('/app/monitores/admin/restituir-box/').status_code, status.HTTP_403_FORBIDDEN)

        # Jefa define clave inválida (<8 chars) -> 400 (para Monitor Box y para Tótem)
        self.client.force_authenticate(user=self.jefa)
        resp_short_box = self.client.patch('/app/monitores/admin/config/', {'nueva_clave_box': '1234567'}, format='json')
        self.assertEqual(resp_short_box.status_code, status.HTTP_400_BAD_REQUEST)
        resp_short_totem = self.client.patch('/app/monitores/admin/config/', {'nueva_clave_totem': '1234567'}, format='json')
        self.assertEqual(resp_short_totem.status_code, status.HTTP_400_BAD_REQUEST)

        # Jefa define claves válidas (>=8 chars) y formato de nombre
        resp_set = self.client.patch(
            '/app/monitores/admin/config/',
            {
                'nueva_clave_box': '98765432',
                'nueva_clave_totem': 'Totem2026!',
                'formato_nombre_box': FormatoNombreBox.NOMBRE_INICIAL,
                'voz_admision': 'es-MX-DaliaNeural',
                'velocidad_voz': 1.05,
            },
            format='json',
        )
        self.assertEqual(resp_set.status_code, status.HTTP_200_OK)
        self.assertTrue(resp_set.data['clave_configurada'])
        self.assertTrue(resp_set.data['clave_totem_configurada'])

        # Obtener token válido antes del lockout desde IP legítima del hospital
        self.client.force_authenticate(user=None)
        r_ok = self.client.post(
            '/app/monitores/box/desbloquear-pantalla/',
            {'clave': '98765432'},
            format='json',
            REMOTE_ADDR='10.0.0.10',
        )
        self.assertEqual(r_ok.status_code, status.HTTP_200_OK)
        token_v1 = r_ok.data['token']

        # 5 intentos fallidos desde IP atacante 10.0.0.99 -> 401 x4, luego 423 en el 5to
        for idx in range(4):
            r_fail = self.client.post(
                '/app/monitores/box/desbloquear-pantalla/',
                {'clave': f'wrong00{idx}'},
                format='json',
                REMOTE_ADDR='10.0.0.99',
            )
            self.assertEqual(r_fail.status_code, status.HTTP_401_UNAUTHORIZED)

        with self.captureOnCommitCallbacks(execute=True):
            r5 = self.client.post(
                '/app/monitores/box/desbloquear-pantalla/',
                {'clave': 'wrong005'},
                format='json',
                REMOTE_ADDR='10.0.0.99',
            )
        self.assertEqual(r5.status_code, status.HTTP_423_LOCKED)
        self.assertTrue(r5.data['bloqueado'])
        self.assertTrue(
            EventoAuditoria.objects.filter(accion=AccionAuditoria.MONITOR_BOX_BLOQUEADO).exists()
        )

        # Incluso con clave correcta, la IP bloqueada sigue en 423
        r_locked = self.client.post(
            '/app/monitores/box/desbloquear-pantalla/',
            {'clave': '98765432'},
            format='json',
            REMOTE_ADDR='10.0.0.99',
        )
        self.assertEqual(r_locked.status_code, status.HTTP_423_LOCKED)

        # La pantalla del hospital con token válido NO se bloquea ni se revoca
        self.assertEqual(self.client.get('/app/monitores/box/snapshot/').status_code, status.HTTP_401_UNAUTHORIZED)
        resp_box_snap = self.client.get(
            '/app/monitores/box/snapshot/',
            HTTP_X_MONITOR_TOKEN=token_v1,
            REMOTE_ADDR='10.0.0.10',
        )
        self.assertEqual(resp_box_snap.status_code, status.HTTP_200_OK)

        # Otra IP diferente tampoco queda bloqueada
        r_other_ip = self.client.post(
            '/app/monitores/box/desbloquear-pantalla/',
            {'clave': '98765432'},
            format='json',
            REMOTE_ADDR='10.0.0.20',
        )
        self.assertEqual(r_other_ip.status_code, status.HTTP_200_OK)

        # Lockout por IP también en Tótem (5 fallos -> 423) sin afectar a otra IP
        for idx in range(4):
            r_t_fail = self.client.post(
                '/app/monitores/totem/desbloquear/',
                {'clave': f'badtotem{idx}'},
                format='json',
                REMOTE_ADDR='10.0.0.88',
            )
            self.assertEqual(r_t_fail.status_code, status.HTTP_401_UNAUTHORIZED)
        r_t_5 = self.client.post(
            '/app/monitores/totem/desbloquear/',
            {'clave': 'badtotem5'},
            format='json',
            REMOTE_ADDR='10.0.0.88',
        )
        self.assertEqual(r_t_5.status_code, status.HTTP_423_LOCKED)
        r_t_status_locked = self.client.get('/app/monitores/totem/estado-acceso/', REMOTE_ADDR='10.0.0.88')
        self.assertTrue(r_t_status_locked.data['bloqueado'])
        r_t_other = self.client.post(
            '/app/monitores/totem/desbloquear/',
            {'clave': 'Totem2026!'},
            format='json',
            REMOTE_ADDR='10.0.0.11',
        )
        self.assertEqual(r_t_other.status_code, status.HTTP_200_OK)

        # Jefa restituye acceso (limpia estado legacy y caché local)
        self.client.force_authenticate(user=self.jefa)
        with self.captureOnCommitCallbacks(execute=True):
            r_unlock = self.client.post('/app/monitores/admin/restituir-box/')
        self.assertEqual(r_unlock.status_code, status.HTTP_200_OK)
        self.assertFalse(r_unlock.data['config']['monitor_box_bloqueado'])
        self.assertTrue(
            EventoAuditoria.objects.filter(accion=AccionAuditoria.MONITOR_BOX_DESBLOQUEADO).exists()
        )

        # Jefa cambia la clave -> revoca token anterior y emite MONITOR_TOKEN_REVOKED
        self.client.force_authenticate(user=self.jefa)
        with patch('app.services.monitor_service.emitir_evento_ws') as mock_ws:
            self.client.patch('/app/monitores/admin/config/', {'nueva_clave_box': '55555555'}, format='json')
            revoked_calls = [
                call for call in mock_ws.call_args_list
                if call.args[0] == 'sgtp_monitor_box_live' and call.args[1] == 'MONITOR_TOKEN_REVOKED'
            ]
            self.assertEqual(len(revoked_calls), 1)

        # Token antiguo debe ser rechazado con 401
        self.client.force_authenticate(user=None)
        resp_revoked = self.client.get(
            '/app/monitores/box/snapshot/',
            HTTP_X_MONITOR_TOKEN=token_v1,
        )
        self.assertEqual(resp_revoked.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_zero_phi_and_unified_history_preserving_box_numero(self):
        # 1. Turnos de recepción: llamado finalizado, cancelado y en atención
        t_fin = ReceptionService.emitir_turno('33445566', 'Ext')
        ReceptionService.llamar_turno(t_fin.id)
        ReceptionService.finalizar_turno(t_fin.id)

        t_can = ReceptionService.emitir_turno('33445566', 'G')
        ReceptionService.llamar_turno(t_can.id)
        ReceptionService.cancelar_turno(t_can.id, motivo='Ausente')

        t_act = ReceptionService.emitir_turno('33445566', 'Med')
        ReceptionService.llamar_turno(t_act.id)

        # 2. Tickets de Box: Finalizado en Box 1, Cancelado en Box 2 (box_actual=None!), En Atencion en Box 3
        tk_fin = self._crear_ticket('Ext-01', ClasificacionTriage.DISCAPACIDAD)
        TriageService.llamar_siguiente_paciente(self.box1.id, self.tecnico, ticket_id=tk_fin.id_ticket)
        TriageService.cerrar_atencion(self.box1.id, self.tecnico, motivo_cierre=MotivoCierreBox.FINALIZADO)

        tk_can = self._crear_ticket('G-01')
        TriageService.llamar_siguiente_paciente(self.box2.id, self.tecnico, ticket_id=tk_can.id_ticket)
        TriageService.cerrar_atencion(self.box2.id, self.tecnico, motivo_cierre=MotivoCierreBox.CANCELADO)

        tk_act = self._crear_ticket('Med-01')
        TriageService.llamar_siguiente_paciente(self.box3.id, self.tecnico, ticket_id=tk_act.id_ticket)

        # Verificar que box_actual fue limpiado en tk_fin y tk_can
        tk_fin.refresh_from_db()
        tk_can.refresh_from_db()
        self.assertIsNone(tk_fin.box_actual)
        self.assertIsNone(tk_can.box_actual)

        # Consultar snapshot público (SIN autenticación)
        resp_pub = self.client.get('/app/monitores/publico/snapshot/')
        self.assertEqual(resp_pub.status_code, status.HTTP_200_OK)
        raw_pub = json.dumps(resp_pub.data)

        # ZERO PHI checks
        for forbidden in ['Valentina', 'Sarmiento', '33445566', '99887766', 'paciente_display', 'paciente_detalle']:
            self.assertNotIn(forbidden, raw_pub)

        # Historial de admisión contiene Finalizado, Cancelado y En Atencion
        adm_hist = resp_pub.data['admision']['historial']
        adm_estados = {item['numero_llamado']: item['estado'] for item in adm_hist}
        self.assertEqual(adm_estados.get('Ext-01'), EstadoTurnoRecepcion.FINALIZADO)
        self.assertEqual(adm_estados.get('G-01'), EstadoTurnoRecepcion.CANCELADO)
        self.assertEqual(adm_estados.get('Med-01'), EstadoTurnoRecepcion.EN_ATENCION)

        # Historial unificado de boxes contiene Finalizado, Cancelado y En Atencion CON box_numero preservado
        box_hist = resp_pub.data['boxes']['historial']
        box_map = {item['numero_llamado']: item for item in box_hist}
        self.assertEqual(box_map['Ext-01']['estado'], EstadoTicket.FINALIZADO)
        self.assertEqual(box_map['Ext-01']['box_numero'], 1)
        self.assertEqual(box_map['G-01']['estado'], EstadoTicket.CANCELADO)
        self.assertEqual(box_map['G-01']['box_numero'], 2)
        self.assertEqual(box_map['Med-01']['estado'], EstadoTicket.EN_ATENCION)
        self.assertEqual(box_map['Med-01']['box_numero'], 3)

        # Snapshot de Monitor Box (con token) sí expone paciente_display formateado, sin DNI ni afiliado
        self.client.force_authenticate(user=self.jefa)
        self.client.patch(
            '/app/monitores/admin/config/',
            {'nueva_clave_box': '12345678', 'formato_nombre_box': FormatoNombreBox.NOMBRE_INICIAL},
            format='json',
        )
        self.client.force_authenticate(user=None)
        token = self.client.post(
            '/app/monitores/box/desbloquear-pantalla/',
            {'clave': '12345678'},
            format='json',
        ).data['token']
        resp_box = self.client.get('/app/monitores/box/snapshot/', HTTP_X_MONITOR_TOKEN=token)
        self.assertEqual(resp_box.status_code, status.HTTP_200_OK)
        self.assertEqual(resp_box.data['llamado_actual']['paciente_display'], 'Valentina S.')
        self.assertNotIn('33445566', json.dumps(resp_box.data))
        self.assertNotIn('99887766', json.dumps(resp_box.data))

        # Endpoint /publico/mi-turno/ normalizado y ZERO PHI
        resp_mi = self.client.get('/app/monitores/publico/mi-turno/?turno=g1')
        self.assertEqual(resp_mi.status_code, status.HTTP_200_OK)
        self.assertEqual(resp_mi.data['numero_llamado'], 'G-01')
        self.assertEqual(resp_mi.data['etapa'], 'cancelado')
        self.assertEqual(resp_mi.data['box_numero'], 2)
        self.assertNotIn('Valentina', json.dumps(resp_mi.data))

    def test_tts_and_push_endpoints_and_vapid_command(self):
        # TTS Admisión y Box
        with patch.object(TTSService, '_run_async_synthesis', return_value=b'ID3_FAKE_MP3'):
            resp_tts_adm = self.client.get('/app/monitores/tts/admision/?turno=ext1&intento=2')
            self.assertEqual(resp_tts_adm.status_code, status.HTTP_200_OK)
            self.assertEqual(resp_tts_adm['Content-Type'], 'audio/mpeg')
            self.assertEqual(resp_tts_adm.content, b'ID3_FAKE_MP3')

            ticket = self._crear_ticket('Ext-09')
            TriageService.llamar_siguiente_paciente(self.box2.id, self.tecnico, ticket_id=ticket.id_ticket)

            # Sin token -> 401
            self.assertEqual(
                self.client.get(f'/app/monitores/tts/box/?ticket_id={ticket.id_ticket}').status_code,
                status.HTTP_401_UNAUTHORIZED,
            )

            self.client.force_authenticate(user=self.jefa)
            self.client.patch('/app/monitores/admin/config/', {'nueva_clave_box': '12345678'}, format='json')
            self.client.force_authenticate(user=None)
            token = self.client.post(
                '/app/monitores/box/desbloquear-pantalla/',
                {'clave': '12345678'},
                format='json',
            ).data['token']
            resp_tts_box = self.client.get(
                f'/app/monitores/tts/box/?ticket_id={ticket.id_ticket}&intento=1',
                HTTP_X_MONITOR_TOKEN=token,
            )
            self.assertEqual(resp_tts_box.status_code, status.HTTP_200_OK)
            self.assertEqual(resp_tts_box['Content-Type'], 'audio/mpeg')

            # Preview para Jefa
            self.client.force_authenticate(user=self.jefa)
            resp_prev = self.client.get('/app/monitores/tts/preview/?canal=admision&voz=es-AR-ElenaNeural&velocidad=1.0')
            self.assertEqual(resp_prev.status_code, status.HTTP_200_OK)

        # Push suscribir / desuscribir + limpieza + payload ZERO PHI + 410 deactivation
        self.client.force_authenticate(user=None)
        ayer = timezone.localdate() - timedelta(days=1)
        SuscripcionPushTurno.objects.create(
            fecha=ayer,
            numero_llamado='Ext-99',
            endpoint='https://fcm.googleapis.com/fcm/send/old',
            p256dh='oldk',
            auth='olda',
        )

        resp_sub = self.client.post(
            '/app/monitores/push/suscribir/',
            {
                'numero_llamado': 'ext1',
                'subscription': {
                    'endpoint': 'https://fcm.googleapis.com/fcm/send/sub1',
                    'keys': {'p256dh': 'pub1', 'auth': 'auth1'},
                },
            },
            format='json',
        )
        self.assertEqual(resp_sub.status_code, status.HTTP_201_CREATED)
        self.assertEqual(resp_sub.data['numero_llamado'], 'Ext-01')
        # Suscripción de ayer eliminada perezosamente
        self.assertFalse(SuscripcionPushTurno.objects.filter(fecha=ayer).exists())

        payload = PushService.construir_payload('Ext-01', 'box', box_numero=3, intentos=2, estado='En Atencion')
        self.assertIn('Box 3', payload['body'])
        self.assertNotIn('Valentina', json.dumps(payload))

        # Simular 410 Gone en _enviar_uno
        sub_obj = SuscripcionPushTurno.objects.get(endpoint='https://fcm.googleapis.com/fcm/send/sub1')
        mock_resp = MagicMock()
        mock_resp.status_code = 410
        exc = WebPushException('Gone', response=mock_resp)
        with patch('app.services.push_service.webpush', side_effect=exc):
            PushService._enviar_uno(
                {'id': sub_obj.id, 'endpoint': sub_obj.endpoint, 'p256dh': sub_obj.p256dh, 'auth': sub_obj.auth},
                json.dumps(payload),
                'priv',
                {'sub': 'mailto:test@hospital.local'},
            )
        sub_obj.refresh_from_db()
        self.assertFalse(sub_obj.activa)

        # Comando generar_claves_vapid
        from io import StringIO
        out = StringIO()
        call_command('generar_claves_vapid', stdout=out)
        output_text = out.getvalue()
        self.assertIn('VAPID_PUBLIC_KEY=', output_text)
        self.assertIn('VAPID_PRIVATE_KEY=', output_text)

    def test_box_recall_no_outer_join_for_update_and_legacy_zero_floor(self):
        ticket = self._crear_ticket('Ext-20')
        self.client.force_authenticate(user=self.tecnico)
        self.client.post(f'/app/boxes/{self.box2.id}/tomar-box/')
        TriageService.llamar_siguiente_paciente(self.box2.id, self.tecnico, ticket_id=ticket.id_ticket)

        # 1 -> 2 -> 3 -> 400 sin LEFT OUTER JOIN en el lock de sgtp_ticket
        Ticket.objects.filter(pk=ticket.pk).update(ultimo_llamado_at=timezone.now() - timedelta(seconds=6))
        with CaptureQueriesContext(connection) as ctx:
            tk2, _ = TriageService.rellamar_paciente_box(self.box2.id, self.tecnico)
        self.assertEqual(tk2.intentos_llamado, 2)

        ticket_lock_queries = [
            q['sql'] for q in ctx.captured_queries
            if 'FROM "sgtp_ticket"' in q['sql'] and 'UPDATE' not in q['sql']
        ]
        # La primera consulta sobre sgtp_ticket (la del lock) no debe tener LEFT OUTER JOIN con sgtp_box
        self.assertTrue(len(ticket_lock_queries) >= 1)
        self.assertNotIn('LEFT OUTER JOIN', ticket_lock_queries[0])

        Ticket.objects.filter(pk=ticket.pk).update(ultimo_llamado_at=timezone.now() - timedelta(seconds=6))
        tk3, _ = TriageService.rellamar_paciente_box(self.box2.id, self.tecnico)
        self.assertEqual(tk3.intentos_llamado, 3)

        Ticket.objects.filter(pk=ticket.pk).update(ultimo_llamado_at=timezone.now() - timedelta(seconds=6))
        with self.assertRaises(DjangoValidationError) as exc_ctx:
            TriageService.rellamar_paciente_box(self.box2.id, self.tecnico)
        self.assertEqual(getattr(exc_ctx.exception, 'code', None), 'max_recalls_reached')

        # Ticket legado (pre-migración) con intentos_llamado=0 debe saltar a 2
        Ticket.objects.filter(pk=ticket.pk).update(
            intentos_llamado=0,
            ultimo_llamado_at=timezone.now() - timedelta(seconds=6),
        )
        tk_legacy, _ = TriageService.rellamar_paciente_box(self.box2.id, self.tecnico)
        self.assertEqual(tk_legacy.intentos_llamado, 2)

        # TurnoRecepcion legado con intentos_llamado=0 debe saltar a 2
        turno = ReceptionService.emitir_turno('33445566', 'G')
        ReceptionService.llamar_turno(turno.id)
        TurnoRecepcion.objects.filter(pk=turno.pk).update(
            intentos_llamado=0,
            ultimo_llamado_at=timezone.now() - timedelta(seconds=6),
        )
        turno_legacy = ReceptionService.rellamar_turno(turno.id)
        self.assertEqual(turno_legacy.intentos_llamado, 2)

    def test_push_service_signs_valid_vapid_headers_and_snapshot_exposes_key(self):
        # Verificar que snapshot público expone exactamente settings.VAPID_PUBLIC_KEY
        snap = MonitorService.obtener_snapshot_publico()
        self.assertEqual(snap['vapid_public_key'], str(getattr(settings, 'VAPID_PUBLIC_KEY', '') or '').strip())
        self.assertTrue(len(snap['vapid_public_key']) > 0)

        # Generar suscripción ECDH P-256 válida para que pywebpush cifre y firme end-to-end
        sub_priv = ec.generate_private_key(ec.SECP256R1())
        raw_p256dh = sub_priv.public_key().public_bytes(
            serialization.Encoding.X962,
            serialization.PublicFormat.UncompressedPoint,
        )
        p256dh_b64 = base64.urlsafe_b64encode(raw_p256dh).rstrip(b'=').decode('ascii')
        auth_b64 = base64.urlsafe_b64encode(os.urandom(16)).rstrip(b'=').decode('ascii')

        sub = PushService.suscribir(
            numero_llamado='Ext-11',
            endpoint='https://fcm.googleapis.com/fcm/send/fake-device-token',
            p256dh=p256dh_b64,
            auth=auth_b64,
        )
        payload = PushService.construir_payload('Ext-11', 'box', box_numero=2, intentos=1, estado='En Atencion')

        mock_post_resp = MagicMock()
        mock_post_resp.status_code = 201
        mock_post_resp.reason = 'Created'
        mock_post_resp.text = ''
        mock_post_resp.headers = {}

        with patch('requests.post', return_value=mock_post_resp) as mock_post:
            PushService._enviar_uno(
                {'id': sub.id, 'endpoint': sub.endpoint, 'p256dh': sub.p256dh, 'auth': sub.auth},
                json.dumps(payload),
                settings.VAPID_PRIVATE_KEY,
                {'sub': settings.VAPID_SUBJECT},
            )

        self.assertEqual(mock_post.call_count, 1)
        call_kwargs = mock_post.call_args.kwargs
        headers = call_kwargs['headers']
        self.assertIn('Authorization', headers)
        self.assertTrue(headers['Authorization'].startswith('vapid t='))
        self.assertIn(',k=', headers['Authorization'])
        self.assertEqual(headers.get('Content-Encoding'), 'aes128gcm')
        self.assertIsInstance(call_kwargs.get('data'), (bytes, bytearray))


class TestMonitorWebSockets(TransactionTestCase):
    async def test_monitor_publico_and_box_ws_auth(self):
        origin_headers = [(b'origin', b'http://localhost:5173')]

        # 1. MonitorPublicoConsumer conecta sin auth
        pub_comm = WebsocketCommunicator(application, '/ws/monitor-publico/', headers=origin_headers)
        connected, _ = await pub_comm.connect()
        self.assertTrue(connected)
        await pub_comm.send_json_to({'type': 'ping', 'timestamp': 123})
        pong = await pub_comm.receive_json_from()
        self.assertEqual(pong['type'], 'pong')
        await pub_comm.disconnect()

        # 2. MonitorBoxConsumer rechaza token inválido con 4003
        bad_comm = WebsocketCommunicator(application, '/ws/monitor-box/', headers=origin_headers)
        connected, _ = await bad_comm.connect()
        self.assertTrue(connected)
        await bad_comm.send_json_to({'type': 'MONITOR_AUTH', 'token': 'invalid-token'})
        err_msg = await bad_comm.receive_json_from()
        self.assertEqual(err_msg['type'], 'AUTH_ERROR')
        close_msg = await bad_comm.receive_output(timeout=2)
        self.assertEqual(close_msg['type'], 'websocket.close')
        self.assertEqual(close_msg['code'], 4003)

        # 3. MonitorBoxConsumer acepta token válido
        from asgiref.sync import sync_to_async

        @sync_to_async
        def _setup_token():
            cfg = ConfiguracionMonitores.get_solo()
            from django.contrib.auth.hashers import make_password
            cfg.clave_box_hash = make_password('7777')
            cfg.monitor_box_bloqueado = False
            cfg.save()
            return MonitorService.generar_token_monitor_box(cfg.token_version)

        valid_token = await _setup_token()
        ok_comm = WebsocketCommunicator(application, '/ws/monitor-box/', headers=origin_headers)
        connected, _ = await ok_comm.connect()
        self.assertTrue(connected)
        await ok_comm.send_json_to({'type': 'MONITOR_AUTH', 'token': valid_token})
        auth_ok = await ok_comm.receive_json_from()
        self.assertEqual(auth_ok['type'], 'AUTH_SUCCESS')
        await ok_comm.disconnect()
