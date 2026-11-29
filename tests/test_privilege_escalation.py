"""
Tests de escalada de privilegios, invalidación activa de sesiones/WS/boxes,
anti-enumeración y saneamiento de PHI en auditoría (Fase 2).
"""
from datetime import time
from unittest.mock import patch
from auditlog.models import LogEntry
from django.conf import settings
from django.contrib.sessions.models import Session
from django.core.cache import cache
from django.core.exceptions import PermissionDenied, ValidationError
from django.test import TestCase
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from app.models.audit import AccionAuditoria, EventoAuditoria
from app.models.box import AsignacionesBox, Box, EstadoBox
from app.models.patient import Paciente
from app.models.reception import EstadoTurnoRecepcion, TurnoRecepcion
from app.models.studies import Estudios, FeedbackComparacionTrazo, RecorteImagenEstudio, TipoMuestra
from app.models.ticket import ClasificacionTriage, EstadoTicket, Ticket
from app.models.user import Personal, RolPersonal
from app.services.audit_service import AuditService
from app.services.auth_service import AuthenticationService
from app.services.reception_service import ReceptionService
from app.services.ticket_service import TicketService


class PrivilegeEscalationAndAuditSecurityTestCase(TestCase):
    def setUp(self):
        cache.clear()
        self.client = APIClient()

        self.admin = Personal.objects.create_user(
            email='admin_esc@hospital.local', password='StrongPass123!',
            nombre='Admin', apellidos='Root', dni=11111111, rol=RolPersonal.ADMIN,
        )
        self.jefa = Personal.objects.create_user(
            email='jefa_esc@hospital.local', password='StrongPass123!',
            nombre='Elena', apellidos='Jefa', dni=22222222, rol=RolPersonal.JEFA,
        )
        self.admision = Personal.objects.create_user(
            email='adm_esc@hospital.local', password='StrongPass123!',
            nombre='Laura', apellidos='Admision', dni=33333333, rol=RolPersonal.ADMISION,
        )
        self.box_user = Personal.objects.create_user(
            email='box_esc@hospital.local', password='StrongPass123!',
            nombre='Lucas', apellidos='Tecnico', dni=44444444, rol=RolPersonal.BOX,
        )
        self.secretaria = Personal.objects.create_user(
            email='sec_esc@hospital.local', password='StrongPass123!',
            nombre='Sofia', apellidos='Secre', dni=55555555, rol=RolPersonal.SECRETARIA,
        )

    def tearDown(self):
        cache.clear()

    def test_jefa_no_puede_escalar_ni_editar_admin_o_jefa_ni_cambiar_propio_rol(self):
        # Jefa intenta escalar a box_user a Admin o Jefa
        self.client.force_authenticate(user=self.jefa)
        for rol_prohibido in (RolPersonal.ADMIN, RolPersonal.JEFA):
            resp = self.client.patch(
                f'/app/users/{self.box_user.pk}/',
                {'rol': rol_prohibido},
                format='json',
            )
            self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)

        # Jefa intenta cambiar password de Admin o de sí misma/otra Jefa
        resp_pwd_admin = self.client.patch(
            f'/app/users/{self.admin.pk}/',
            {'password': 'NewStrongPass999!'},
            format='json',
        )
        self.assertEqual(resp_pwd_admin.status_code, status.HTTP_403_FORBIDDEN)

        resp_pwd_jefa = self.client.patch(
            f'/app/users/{self.jefa.pk}/',
            {'password': 'NewStrongPass999!'},
            format='json',
        )
        self.assertEqual(resp_pwd_jefa.status_code, status.HTTP_403_FORBIDDEN)

        # Nadie (ni Admin) puede cambiar su propio rol
        self.client.force_authenticate(user=self.admin)
        resp_self_rol = self.client.patch(
            f'/app/users/{self.admin.pk}/',
            {'rol': RolPersonal.BOX},
            format='json',
        )
        self.assertEqual(resp_self_rol.status_code, status.HTTP_403_FORBIDDEN)

    def test_validate_password_en_serializer_y_servicio(self):
        self.client.force_authenticate(user=self.jefa)
        # Contraseña débil/común rechazada por validate_password en serializer
        resp_weak = self.client.post(
            '/app/users/',
            {
                'email': 'debil@hospital.local',
                'password': 'password',
                'nombre': 'Juan',
                'apellidos': 'Perez',
                'dni': 66666666,
                'rol': RolPersonal.BOX,
            },
            format='json',
        )
        self.assertEqual(resp_weak.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('password', resp_weak.data)

        # Contraseña débil rechazada en AuthenticationService.crear_personal
        with self.assertRaises(ValidationError):
            AuthenticationService.crear_personal(
                {
                    'email': 'debil2@hospital.local',
                    'password': '123',
                    'nombre': 'Juan',
                    'apellidos': 'Perez',
                    'dni': 66666667,
                    'rol': RolPersonal.BOX,
                },
                creador=self.jefa,
            )

    def test_invalidacion_activa_al_bloquear_borrar_y_cambiar_rol(self):
        # Iniciar sesión real para box_user y asignarle un box
        self.client.post(
            '/app/auth/login/',
            {'email': self.box_user.email, 'password': 'StrongPass123!'},
            format='json',
        )
        self.assertGreaterEqual(Session.objects.count(), 1)
        box = Box.objects.create(numero=5, estado=EstadoBox.DISPONIBLE, personal_actual=self.box_user)

        with patch('app.services.auth_service.get_channel_layer') as mock_cl:
            channel_calls = []

            async def _fake_send(group, msg):
                channel_calls.append((group, msg))

            mock_cl.return_value.group_send = _fake_send
            self.box_user.bloquear()

        self.assertTrue(any(g == f"ws_user_{self.box_user.pk}" and m.get('type') == 'force_disconnect' for g, m in channel_calls))
        box.refresh_from_db()
        self.assertIsNone(box.personal_actual)
        # La sesión del usuario bloqueado fue eliminada de django_session
        session_uids = [s.get_decoded().get('_auth_user_id') for s in Session.objects.all()]
        self.assertNotIn(str(self.box_user.pk), session_uids)

        # Reactivar y probar cambio de rol -> invalida sesión
        self.box_user.desbloquear()
        self.client.post('/app/auth/login/', {'email': self.box_user.email, 'password': 'StrongPass123!'}, format='json')
        admin_client = APIClient()
        admin_client.force_authenticate(user=self.admin)
        resp = admin_client.patch(f'/app/users/{self.box_user.pk}/', {'rol': RolPersonal.ADMISION}, format='json')
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        session_uids_after_role = [s.get_decoded().get('_auth_user_id') for s in Session.objects.all()]
        self.assertNotIn(str(self.box_user.pk), session_uids_after_role)

    def test_desbloqueo_jerarquico_secretaria_y_jefa(self):
        self.admin.activo = False
        self.admin.save()
        self.jefa.activo = False
        self.jefa.save()
        self.secretaria.activo = False
        self.secretaria.save()
        self.admision.activo = False
        self.admision.save()

        # Secretaria solo puede desbloquear Admision/Box, nunca Admin/Jefa/Secretaria
        with self.assertRaises(PermissionDenied):
            AuthenticationService.desbloquear_cuenta(self.admin.pk, self.secretaria)
        with self.assertRaises(PermissionDenied):
            AuthenticationService.desbloquear_cuenta(self.jefa.pk, self.secretaria)
        with self.assertRaises(PermissionDenied):
            AuthenticationService.desbloquear_cuenta(self.secretaria.pk, self.secretaria)

        unlocked_adm = AuthenticationService.desbloquear_cuenta(self.admision.pk, self.secretaria)
        self.assertTrue(unlocked_adm.activo)

        # Jefa no puede desbloquear Admin ni Jefa
        self.jefa.activo = True
        self.jefa.save()
        with self.assertRaises(PermissionDenied):
            AuthenticationService.desbloquear_cuenta(self.admin.pk, self.jefa)
        with self.assertRaises(PermissionDenied):
            AuthenticationService.desbloquear_cuenta(self.jefa.pk, self.jefa)

    def test_emergency_unlock_mensaje_uniforme(self):
        token = settings.EMERGENCY_UNLOCK_SECRET_TOKEN
        for payload in (
            {'email': self.jefa.email, 'token_emergencia': 'bad-token'},
            {'email': 'noexiste@hospital.local', 'token_emergencia': token},
            {'email': self.admision.email, 'token_emergencia': token},
        ):
            resp = self.client.post('/app/auth/emergency-unlock/', payload, format='json')
            self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)
            self.assertEqual(resp.data['detail'], 'No se pudo completar el desbloqueo de emergencia.')

    def test_ticket_service_oculta_admin_a_jefa(self):
        rend_jefa = TicketService.obtener_rendimiento_personal(solicitante=self.jefa)
        roles_jefa = {p['rol'] for p in rend_jefa['personal']}
        self.assertNotIn(RolPersonal.ADMIN, roles_jefa)

        rend_admin = TicketService.obtener_rendimiento_personal(solicitante=self.admin)
        roles_admin = {p['rol'] for p in rend_admin['personal']}
        self.assertIn(RolPersonal.ADMIN, roles_admin)

        with self.assertRaises(Exception):
            TicketService.obtener_tickets_por_personal(self.admin.pk, solicitante=self.jefa)

    def test_auditoria_sin_phi_y_7_acciones_y_ocultar_admin_a_jefa(self):
        # 1. Paciente.__str__ y auditlog sin nombre/apellidos/num_obra_social
        p = Paciente.objects.create(
            dni=41222333, obra_social='OSDE', num_obra_social='998877-00',
            nombre='SecretoNombre', apellidos='SecretoApellido',
        )
        self.assertNotIn('SecretoNombre', str(p))
        self.assertNotIn('SecretoApellido', str(p))
        entry_p = LogEntry.objects.filter(object_id=str(p.pk)).order_by('-id').first()
        self.assertIsNotNone(entry_p)
        self.assertNotIn('SecretoNombre', str(entry_p.changes))
        self.assertNotIn('998877-00', str(entry_p.changes))

        # 2. Modelos OCR excluyen imagen_muestra / imagen_consulta en auditlog
        rec = RecorteImagenEstudio.objects.create(
            texto_detectado='glucemia',
            imagen_muestra='data:image/webp;base64,AAAABBBBCCCC',
        )
        entry_rec = LogEntry.objects.filter(object_id=str(rec.pk)).order_by('-id').first()
        self.assertNotIn('AAAABBBBCCCC', str(entry_rec.changes))

        fb = FeedbackComparacionTrazo.objects.create(
            recorte_historico=rec, es_correcto=True,
            imagen_consulta='data:image/webp;base64,DDDDEEEEFFFF',
        )
        entry_fb = LogEntry.objects.filter(object_id=str(fb.pk)).order_by('-id').first()
        self.assertNotIn('DDDDEEEEFFFF', str(entry_fb.changes))

        # 3. EventoAuditoria en Ticket/Paciente sin PHI en claro
        est = Estudios.objects.create(codigo_practica='AUD-1', nombre='Colesterol', tipo_muestra=TipoMuestra.SUERO)
        self.client.force_authenticate(user=self.admision)
        with self.captureOnCommitCallbacks(execute=True):
            resp_t = self.client.post('/app/tickets/', {
                'num_totem': 'Ext-77', 'paciente': p.pk,
                'clasificacion_triage': ClasificacionTriage.GUARDIA, 'estudios_ids': [est.id],
            }, format='json')
        self.assertEqual(resp_t.status_code, status.HTTP_201_CREATED)

        ev_ticket = EventoAuditoria.objects.filter(accion=AccionAuditoria.TICKET_CREADO).order_by('-id').first()
        self.assertIsNotNone(ev_ticket)
        self.assertNotIn('41222333', ev_ticket.descripcion)
        self.assertNotIn('998877-00', str(ev_ticket.metadata))
        self.assertNotIn('41222333', str(ev_ticket.metadata))
        self.assertEqual(ev_ticket.metadata.get('dni_enmascarado'), '41.***.333')

        # 4. 7 acciones de auditoría faltantes + ocultar eventos Admin a Jefa
        self.client.force_authenticate(user=self.admin)
        with self.captureOnCommitCallbacks(execute=True):
            # Admin genera evento propio
            self.client.get('/app/auditoria/exportar/')
            # Admin elimina lógicamente a box_user -> PersonalViewSet.perform_destroy auditado
            self.assertEqual(self.client.delete(f'/app/users/{self.box_user.pk}/').status_code, status.HTTP_204_NO_CONTENT)

        # Jefa crea habilitación nocturna, reactiva y revoca lote
        self.client.force_authenticate(user=self.jefa)
        with self.captureOnCommitCallbacks(execute=True):
            resp_hab = self.client.post('/app/users/habilitaciones-horarias/', {
                'personal': self.admision.pk,
                'fecha': str(timezone.localdate()),
                'hora_inicio': '22:00:00',
                'hora_fin': '05:00:00',
                'motivo': 'Guardia nocturna',
            }, format='json')
            self.assertEqual(resp_hab.status_code, status.HTTP_201_CREATED)
            hab_id = resp_hab.data['tramos'][0]['id']
            self.assertEqual(self.client.delete(f'/app/users/habilitaciones-horarias/{hab_id}/').status_code, status.HTTP_204_NO_CONTENT)
            self.assertEqual(self.client.patch(f'/app/users/habilitaciones-horarias/{hab_id}/reactivar/').status_code, status.HTTP_200_OK)
            self.assertEqual(
                self.client.post('/app/users/habilitaciones-horarias/revocar-lote/', {
                    'personal_id': self.admision.pk, 'alcance': 'todas',
                }, format='json').status_code,
                status.HTTP_200_OK,
            )

            # ReceptionService.finalizar_turno audita y rechaza turno ya finalizado
            turno = TurnoRecepcion.objects.create(
                dni='41222333', prefijo='Ext', numero_secuencia=50,
                numero_llamado='Ext-50', categoria_label='Extracción', estado=EstadoTurnoRecepcion.PENDIENTE,
            )
            ReceptionService.finalizar_turno(str(turno.id), usuario=self.admision)
        with self.assertRaises(ValidationError):
            ReceptionService.finalizar_turno(str(turno.id), usuario=self.admision)

        # DispararEnvioReporteView audita REPORTE_ENVIADO
        with self.captureOnCommitCallbacks(execute=True):
            with patch('app.services.reports.report_facade.ReportFacade.enviar_reporte_diario_por_email') as mock_mail:
                from app.models.report import HistorialReporteDiario
                mock_mail.return_value = HistorialReporteDiario.objects.create(
                    fecha_reporte=timezone.localdate(),
                    destinatarios_notificados='secre@hospital.local',
                    exitoso=True,
                )
                resp_rep = self.client.post('/app/reports/disparar-envio/', {'email_destinatario': 'secre@hospital.local'}, format='json')
                self.assertEqual(resp_rep.status_code, status.HTTP_200_OK)
        self.assertTrue(EventoAuditoria.objects.filter(accion=AccionAuditoria.REPORTE_ENVIADO).exists())

        # Jefa NO ve eventos de Admin
        qs_jefa = AuditService.queryset_visible_para(self.jefa)
        self.assertFalse(qs_jefa.filter(usuario=self.admin).exists())
        self.assertFalse(qs_jefa.filter(rol_usuario=RolPersonal.ADMIN).exists())
