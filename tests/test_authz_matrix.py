"""
Tests de matriz completa de autorización (Endpoint x Rol) y cierre de IDOR horizontal en Box (Fase 2).
"""
from django.core.cache import cache
from django.test import TestCase
from rest_framework import status
from rest_framework.test import APIClient

from app.models.box import AsignacionesBox, Box, EstadoBox, MotivoCierreBox
from app.models.patient import Paciente
from app.models.reception import TurnoRecepcion, EstadoTurnoRecepcion
from app.models.studies import Estudios, TipoMuestra
from app.models.ticket import ClasificacionTriage, EstadoTicket, Ticket
from app.models.user import Personal, RolPersonal
from app.schemas.box import BoxSerializer


class AuthzMatrixAndBoxIdorTestCase(TestCase):
    def setUp(self):
        cache.clear()
        self.client = APIClient()

        self.admin = Personal.objects.create_user(
            email='admin_m@hospital.local', password='Password123!',
            nombre='Admin', apellidos='Uno', dni=10000001, rol=RolPersonal.ADMIN,
        )
        self.jefa = Personal.objects.create_user(
            email='jefa_m@hospital.local', password='Password123!',
            nombre='Jefa', apellidos='Uno', dni=10000002, rol=RolPersonal.JEFA,
        )
        self.admision = Personal.objects.create_user(
            email='admision_m@hospital.local', password='Password123!',
            nombre='Admision', apellidos='Uno', dni=10000003, rol=RolPersonal.ADMISION,
        )
        self.box_a = Personal.objects.create_user(
            email='box_a@hospital.local', password='Password123!',
            nombre='Tecnico', apellidos='Alfa', dni=10000004, rol=RolPersonal.BOX,
        )
        self.box_b = Personal.objects.create_user(
            email='box_b@hospital.local', password='Password123!',
            nombre='Tecnico', apellidos='Beta', dni=10000005, rol=RolPersonal.BOX,
        )
        self.secretaria = Personal.objects.create_user(
            email='secretaria_m@hospital.local', password='Password123!',
            nombre='Secre', apellidos='Uno', dni=10000006, rol=RolPersonal.SECRETARIA,
        )

        self.paciente = Paciente.objects.create(
            dni=40123456, obra_social='OSDE', num_obra_social='12345-00',
            nombre='Carlos', apellidos='Gomez',
        )
        self.estudio = Estudios.objects.create(
            codigo_practica='MAT-01', nombre='Glucemia', tipo_muestra=TipoMuestra.SUERO, activo=True,
        )
        self.box1 = Box.objects.create(numero=1, discapacidad=True, estado=EstadoBox.DISPONIBLE)
        self.box2 = Box.objects.create(numero=2, discapacidad=False, estado=EstadoBox.DISPONIBLE)
        self.box_off = Box.objects.create(numero=3, discapacidad=False, estado=EstadoBox.FUERA_DE_SERVICIO)

        self.ticket_pendiente = Ticket.objects.create(
            num_totem='Ext-01', paciente=self.paciente, personal_admision=self.admision,
            clasificacion_triage=ClasificacionTriage.EXTRACCION_CON_TURNO, estado=EstadoTicket.PENDIENTE,
        )
        self.ticket_finalizado = Ticket.objects.create(
            num_totem='Ext-02', paciente=self.paciente, personal_admision=self.admision,
            clasificacion_triage=ClasificacionTriage.EXTRACCION_CON_TURNO, estado=EstadoTicket.FINALIZADO,
        )
        self.turno = TurnoRecepcion.objects.create(
            dni='40123456', prefijo='Ext', numero_secuencia=1,
            numero_llamado='Ext-01', categoria_label='Extracción', estado=EstadoTurnoRecepcion.PENDIENTE,
        )

    def tearDown(self):
        cache.clear()

    def _auth(self, user):
        self.client.force_authenticate(user=user)

    def test_tickets_matrix_q4(self):
        # Anon -> 401/403
        self._auth(None)
        self.assertIn(self.client.get('/app/tickets/').status_code, (401, 403))

        # Secretaria sin acceso a tickets (list, cola, retrieve, create, notificaciones)
        self._auth(self.secretaria)
        for url in (
            '/app/tickets/',
            '/app/tickets/cola-espera/',
            f'/app/tickets/{self.ticket_pendiente.id_ticket}/',
            '/app/tickets/notificaciones-estudios/',
        ):
            self.assertEqual(self.client.get(url).status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.post('/app/tickets/', {}, format='json').status_code, status.HTTP_403_FORBIDDEN)

        # Box: list/cola-espera solo PENDIENTE/EN_ATENCION, retrieve histórico permitido (Q4-A)
        self._auth(self.box_a)
        resp_list = self.client.get('/app/tickets/')
        self.assertEqual(resp_list.status_code, status.HTTP_200_OK)
        ids = [t['id_ticket'] for t in resp_list.data.get('results', resp_list.data)]
        self.assertIn(str(self.ticket_pendiente.id_ticket), ids)
        self.assertNotIn(str(self.ticket_finalizado.id_ticket), ids)

        self.assertEqual(
            self.client.get(f'/app/tickets/{self.ticket_finalizado.id_ticket}/').status_code,
            status.HTTP_200_OK,
        )
        # Box NO puede create, notificaciones, etiquetas, update, destroy
        self.assertEqual(
            self.client.post('/app/tickets/', {
                'num_totem': 'Ext-99', 'paciente': self.paciente.pk,
                'clasificacion_triage': ClasificacionTriage.GUARDIA, 'estudios_ids': [self.estudio.id],
            }, format='json').status_code,
            status.HTTP_403_FORBIDDEN,
        )
        self.assertEqual(self.client.get('/app/tickets/notificaciones-estudios/').status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(
            self.client.post('/app/tickets/notificaciones-estudios/marcar-todas-leidas/').status_code,
            status.HTTP_403_FORBIDDEN,
        )
        self.assertEqual(
            self.client.post(
                f'/app/tickets/{self.ticket_pendiente.id_ticket}/marcar-etiquetas-impresas/',
                {'study_ids': [1]}, format='json',
            ).status_code,
            status.HTTP_403_FORBIDDEN,
        )
        self.assertEqual(
            self.client.patch(f'/app/tickets/{self.ticket_pendiente.id_ticket}/', {}, format='json').status_code,
            status.HTTP_403_FORBIDDEN,
        )
        self.assertEqual(
            self.client.delete(f'/app/tickets/{self.ticket_pendiente.id_ticket}/').status_code,
            status.HTTP_403_FORBIDDEN,
        )

        # Admision: create, notificaciones y etiquetas permitidos; update/destroy prohibidos
        self._auth(self.admision)
        self.assertEqual(self.client.get('/app/tickets/notificaciones-estudios/').status_code, status.HTTP_200_OK)
        self.assertEqual(
            self.client.patch(f'/app/tickets/{self.ticket_pendiente.id_ticket}/', {}, format='json').status_code,
            status.HTTP_403_FORBIDDEN,
        )
        self.assertEqual(
            self.client.delete(f'/app/tickets/{self.ticket_pendiente.id_ticket}/').status_code,
            status.HTTP_403_FORBIDDEN,
        )

    def test_boxes_matrix_campos_y_asignaciones(self):
        # Admision y Secretaria no acceden a /boxes/ ni /boxes/estado-general/
        for rol_user in (self.admision, self.secretaria):
            self._auth(rol_user)
            self.assertEqual(self.client.get('/app/boxes/').status_code, status.HTTP_403_FORBIDDEN)
            self.assertEqual(self.client.get('/app/boxes/estado-general/').status_code, status.HTTP_403_FORBIDDEN)
            self.assertEqual(self.client.get('/app/boxes/asignaciones/').status_code, status.HTTP_403_FORBIDDEN)

        # Box: no puede create, destroy ni asignaciones
        self._auth(self.box_a)
        self.assertEqual(self.client.get('/app/boxes/').status_code, status.HTTP_200_OK)
        self.assertEqual(self.client.get('/app/boxes/estado-general/').status_code, status.HTTP_200_OK)
        self.assertEqual(self.client.get('/app/boxes/asignaciones/').status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(
            self.client.post('/app/boxes/', {'numero': 99}, format='json').status_code,
            status.HTTP_403_FORBIDDEN,
        )
        self.assertEqual(self.client.delete(f'/app/boxes/{self.box1.id}/').status_code, status.HTTP_403_FORBIDDEN)

        # Box solo puede editar 'estado' (nunca numero, activo, discapacidad, personal_actual)
        for campo_prohibido in (
            {'numero': 88},
            {'activo': False},
            {'discapacidad': False},
            {'personal_actual': self.box_b.pk},
        ):
            resp = self.client.patch(f'/app/boxes/{self.box1.id}/', campo_prohibido, format='json')
            self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN, msg=f"Falló bloqueo para {campo_prohibido}")

        # Box no puede modificar box Fuera de servicio
        self.assertEqual(
            self.client.patch(f'/app/boxes/{self.box_off.id}/', {'estado': EstadoBox.DISPONIBLE}, format='json').status_code,
            status.HTTP_403_FORBIDDEN,
        )

        # BoxSerializer.get_paciente_actual_detalle oculta paciente_nombre a roles no asistenciales de box
        self.box1.estado = EstadoBox.EN_ATENCION
        self.box1.personal_actual = self.box_a
        self.box1.save()
        AsignacionesBox.objects.create(box=self.box1, personal=self.box_a, ticket=self.ticket_pendiente)

        class _FakeReq:
            def __init__(self, user):
                self.user = user

        data_box = BoxSerializer(self.box1, context={'request': _FakeReq(self.box_a)}).data
        self.assertIn('paciente_nombre', data_box['paciente_actual_detalle'])
        data_adm = BoxSerializer(self.box1, context={'request': _FakeReq(self.admision)}).data
        self.assertNotIn('paciente_nombre', data_adm['paciente_actual_detalle'])

        # Jefa/Admin acceden a asignaciones
        self._auth(self.jefa)
        self.assertEqual(self.client.get('/app/boxes/asignaciones/').status_code, status.HTTP_200_OK)

    def test_pacientes_reception_ocr_y_estudios_matrix(self):
        # Reception: Box y Secretaria rechazados
        for rol_user in (self.box_a, self.secretaria):
            self._auth(rol_user)
            self.assertEqual(self.client.get('/app/turnos-recepcion/').status_code, status.HTTP_403_FORBIDDEN)
            self.assertEqual(self.client.post(f'/app/turnos-recepcion/{self.turno.id}/llamar/').status_code, status.HTTP_403_FORBIDDEN)

        # Pacientes: Secretaria sin acceso; Box solo lectura individual/buscar/historial; Jefa/Admin list/destroy
        self._auth(self.secretaria)
        self.assertEqual(self.client.get('/app/patients/buscar/?q=4012').status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.get(f'/app/patients/{self.paciente.pk}/historial/').status_code, status.HTTP_403_FORBIDDEN)

        self._auth(self.box_a)
        self.assertEqual(self.client.get('/app/patients/buscar/?q=4012').status_code, status.HTTP_200_OK)
        self.assertEqual(self.client.get(f'/app/patients/{self.paciente.pk}/').status_code, status.HTTP_200_OK)
        self.assertEqual(self.client.get(f'/app/patients/{self.paciente.pk}/historial/').status_code, status.HTTP_200_OK)
        self.assertEqual(self.client.get('/app/patients/').status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.post('/app/patients/', {}, format='json').status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.patch(f'/app/patients/{self.paciente.pk}/', {'obra_social': 'X'}, format='json').status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.delete(f'/app/patients/{self.paciente.pk}/').status_code, status.HTTP_403_FORBIDDEN)

        self._auth(self.admision)
        self.assertEqual(self.client.get('/app/patients/').status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.delete(f'/app/patients/{self.paciente.pk}/').status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.patch(f'/app/patients/{self.paciente.pk}/', {'obra_social': 'OSDE'}, format='json').status_code, status.HTTP_200_OK)

        # OCR: Box y Secretaria sin acceso; Admision y Jefa no pueden PATCH configuracion; Admin sí puede
        for rol_user in (self.box_a, self.secretaria):
            self._auth(rol_user)
            self.assertEqual(self.client.get('/app/ocr/patrones/').status_code, status.HTTP_403_FORBIDDEN)
            self.assertEqual(self.client.get('/app/ocr/configuracion/').status_code, status.HTTP_403_FORBIDDEN)
            self.assertEqual(self.client.post('/app/ocr/escanear-receta/', {'textos': ['glucemia']}, format='json').status_code, status.HTTP_403_FORBIDDEN)

        self._auth(self.admision)
        self.assertEqual(self.client.get('/app/ocr/patrones/').status_code, status.HTTP_200_OK)
        self.assertEqual(self.client.get('/app/ocr/configuracion/').status_code, status.HTTP_200_OK)
        self.assertEqual(
            self.client.patch('/app/ocr/configuracion/', {'entrenamiento_habilitado': True}, format='json').status_code,
            status.HTTP_403_FORBIDDEN,
        )

        self._auth(self.jefa)
        self.assertEqual(self.client.get('/app/ocr/configuracion/').status_code, status.HTTP_200_OK)
        self.assertEqual(
            self.client.patch('/app/ocr/configuracion/', {'entrenamiento_habilitado': True}, format='json').status_code,
            status.HTTP_403_FORBIDDEN,
        )

        self._auth(self.admin)
        self.assertEqual(
            self.client.patch('/app/ocr/configuracion/', {'entrenamiento_habilitado': True}, format='json').status_code,
            status.HTTP_200_OK,
        )

        # Estudios: Secretaria 403; Box y Admision GET 200
        self._auth(self.secretaria)
        self.assertEqual(self.client.get('/app/studies/').status_code, status.HTTP_403_FORBIDDEN)
        self._auth(self.box_a)
        self.assertEqual(self.client.get('/app/studies/').status_code, status.HTTP_200_OK)

    def test_idor_horizontal_box(self):
        # Técnico A toma Box 1 y llama paciente
        self._auth(self.box_a)
        self.assertEqual(self.client.post(f'/app/boxes/{self.box1.id}/tomar-box/').status_code, status.HTTP_200_OK)
        self.assertEqual(self.client.post(f'/app/boxes/{self.box1.id}/llamar-siguiente/').status_code, status.HTTP_200_OK)

        # Técnico A NO puede tomar ni llamar en Box 2 mientras tiene atención abierta en Box 1
        self.assertEqual(self.client.post(f'/app/boxes/{self.box2.id}/tomar-box/').status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(self.client.post(f'/app/boxes/{self.box2.id}/llamar-siguiente/').status_code, status.HTTP_400_BAD_REQUEST)

        # Técnico B NO puede cerrar atención, rellamar, modificar estudios ni tomar el Box 1 de Técnico A
        self._auth(self.box_b)
        self.assertEqual(
            self.client.post(f'/app/boxes/{self.box1.id}/cerrar-atencion/', {'motivo_cierre': MotivoCierreBox.FINALIZADO}, format='json').status_code,
            status.HTTP_403_FORBIDDEN,
        )
        self.assertEqual(self.client.post(f'/app/boxes/{self.box1.id}/rellamar/').status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.post(f'/app/boxes/{self.box1.id}/tomar-box/').status_code, status.HTTP_403_FORBIDDEN)

        # Técnico B toma Box 2 disponible; Técnico A no puede robar Box 2 ocupado aunque esté Disponible
        self.assertEqual(self.client.post(f'/app/boxes/{self.box2.id}/tomar-box/').status_code, status.HTTP_200_OK)

        # Técnico A cierra su propia atención en Box 1 -> 200 OK
        self._auth(self.box_a)
        self.assertEqual(
            self.client.post(f'/app/boxes/{self.box1.id}/cerrar-atencion/', {'motivo_cierre': MotivoCierreBox.FINALIZADO}, format='json').status_code,
            status.HTTP_200_OK,
        )
        # Técnico A intenta tomar Box 2 ocupado por Técnico B -> 403 Forbidden
        self.assertEqual(self.client.post(f'/app/boxes/{self.box2.id}/tomar-box/').status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.post(f'/app/boxes/{self.box2.id}/llamar-siguiente/').status_code, status.HTTP_403_FORBIDDEN)
