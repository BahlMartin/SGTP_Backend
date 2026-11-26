"""
Tests de integración para unicidad diaria de num_totem en ART,
filtro ?fecha=hoy&all_today=true, consumo de ReservaNumeroManual y sincronización Tótem-Admisión.
"""
from datetime import datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.test import TestCase
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from app.models.patient import Paciente
from app.models.reception import ReservaNumeroManual, CategoriaTurnoRecepcion
from app.models.studies import Estudios, TipoMuestra
from app.models.ticket import Ticket, TicketEstudios, EstadoTicket, ClasificacionTriage
from app.models.user import Personal, RolPersonal
from app.services.ticket_service import TicketService


ARG_TZ = ZoneInfo('America/Argentina/Buenos_Aires')


class TicketUniquenessAndTotemSyncTestCase(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.admision = Personal.objects.create_user(
            email='admision_uniq@hospital.local',
            password='Password123!',
            nombre='Carla',
            apellidos='Mendez',
            dni=28111222,
            rol=RolPersonal.ADMISION,
        )
        self.jefa = Personal.objects.create_user(
            email='jefa_uniq@hospital.local',
            password='Password123!',
            nombre='Laura',
            apellidos='Gomez',
            dni=24111222,
            rol=RolPersonal.JEFA,
        )
        self.paciente1 = Paciente.objects.create(
            dni=35111222,
            obra_social='OSDE',
            num_obra_social='12345-00',
            nombre='Juan',
            apellidos='Perez',
        )
        self.paciente2 = Paciente.objects.create(
            dni=35222333,
            obra_social='IOMA',
            num_obra_social='67890-01',
            nombre='Maria',
            apellidos='Lopez',
        )
        self.estudio = Estudios.objects.create(
            codigo_practica='HEM-UNIQ',
            nombre='Hemograma Completo',
            tipo_muestra=TipoMuestra.SANGRE,
            activo=True,
        )

    def test_unicidad_diaria_incluye_tickets_cancelados(self):
        """Un num_totem utilizado hoy en un ticket Cancelado sigue bloqueado el resto del día."""
        Ticket.objects.create(
            num_totem='G-01',
            personal_admision=self.admision,
            paciente=self.paciente1,
            clasificacion_triage=ClasificacionTriage.GUARDIA,
            estado=EstadoTicket.CANCELADO,
        )

        self.client.force_authenticate(user=self.admision)
        resp = self.client.post(
            '/app/tickets/',
            {
                'num_totem': 'G-1',
                'paciente': self.paciente2.pk,
                'clasificacion_triage': ClasificacionTriage.GUARDIA,
                'estudios_ids': [self.estudio.id],
            },
            format='json',
        )
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('num_totem', resp.data)
        self.assertIn('ya fue utilizado hoy', str(resp.data['num_totem']))

    def test_reserva_manual_bloquea_otro_token_y_permite_mismo_token(self):
        """Una ReservaNumeroManual activa bloquea otro token y se consume al emitir con el propio."""
        hoy = timezone.localdate()
        ReservaNumeroManual.objects.create(
            fecha=hoy,
            prefijo=CategoriaTurnoRecepcion.EXTRACCION,
            numero_secuencia=5,
            numero_llamado='Ext-05',
            reservation_token='token-operador-A',
            operador=self.admision,
            activa=True,
            consumida=False,
            expires_at=timezone.now() + timedelta(minutes=10),
        )

        self.client.force_authenticate(user=self.admision)
        # Otro token -> rechazado
        resp_conflict = self.client.post(
            '/app/tickets/',
            {
                'num_totem': 'Ext-05',
                'reservation_token': 'token-operador-B',
                'paciente': self.paciente1.pk,
                'clasificacion_triage': ClasificacionTriage.EXTRACCION_CON_TURNO,
                'estudios_ids': [self.estudio.id],
            },
            format='json',
        )
        self.assertEqual(resp_conflict.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('ya fue utilizado hoy', str(resp_conflict.data))

        # Mismo token -> permitido y reserva consumida
        resp_ok = self.client.post(
            '/app/tickets/',
            {
                'num_totem': 'Ext-05',
                'reservation_token': 'token-operador-A',
                'paciente': self.paciente1.pk,
                'clasificacion_triage': ClasificacionTriage.EXTRACCION_CON_TURNO,
                'estudios_ids': [self.estudio.id],
            },
            format='json',
        )
        self.assertEqual(resp_ok.status_code, status.HTTP_201_CREATED)
        reserva = ReservaNumeroManual.objects.get(reservation_token='token-operador-A')
        self.assertFalse(reserva.activa)
        self.assertTrue(reserva.consumida)

    def test_ventana_art_nocturna_22_30_art_es_hoy(self):
        """Entre las 21:00 y 23:59 ART (ya día siguiente en UTC), debe usarse fecha local ART."""
        # 2026-11-26 22:30 ART == 2026-11-27 01:30 UTC
        dt_noche_art = datetime(2026, 11, 26, 22, 30, 0, tzinfo=ARG_TZ)

        with patch('django.utils.timezone.now', return_value=dt_noche_art):
            ticket = Ticket.objects.create(
                num_totem='Med-01',
                personal_admision=self.admision,
                paciente=self.paciente1,
                clasificacion_triage=ClasificacionTriage.MEDICOS,
                estado=EstadoTicket.PENDIENTE,
            )
            Ticket.objects.filter(pk=ticket.pk).update(fecha_hora_admision=dt_noche_art)
            TicketEstudios.objects.create(ticket=ticket, estudio=self.estudio)

            # Verificar que rendimiento y resumen toman localdate (2026-11-26) y contabilizan el ticket
            rendimiento = TicketService.obtener_rendimiento_personal()
            self.assertEqual(rendimiento['fecha'], '2026-11-26')
            self.assertEqual(rendimiento['tickets_por_personal'].get(str(self.admision.id_personal)), 1)

            resumen = TicketService.obtener_resumen_estudios()
            self.assertEqual(resumen['fecha'], '2026-11-26')
            self.assertEqual(resumen['total_estudios_realizados'], 1)

            # Verificar filtro ?fecha=hoy&all_today=true devuelve este ticket y bloquea Med-01
            self.client.force_authenticate(user=self.admision)
            list_resp = self.client.get('/app/tickets/?fecha=hoy&all_today=true')
            self.assertEqual(list_resp.status_code, status.HTTP_200_OK)
            self.assertIsInstance(list_resp.data, list)
            self.assertEqual(len(list_resp.data), 1)
            self.assertEqual(list_resp.data[0]['num_totem'], 'Med-01')

            dup_resp = self.client.post(
                '/app/tickets/',
                {
                    'num_totem': 'Med-01',
                    'paciente': self.paciente2.pk,
                    'clasificacion_triage': ClasificacionTriage.MEDICOS,
                    'estudios_ids': [self.estudio.id],
                },
                format='json',
            )
            self.assertEqual(dup_resp.status_code, status.HTTP_400_BAD_REQUEST)

    def test_filtro_fecha_hoy_y_all_today_omite_ayer_y_paginacion(self):
        """?fecha=hoy&all_today=true retorna todos los tickets de hoy (orden desc) y excluye ayer."""
        ayer = timezone.now() - timedelta(days=1)
        t_ayer = Ticket.objects.create(
            num_totem='Ext-99',
            personal_admision=self.admision,
            paciente=self.paciente1,
            clasificacion_triage=ClasificacionTriage.EXTRACCION_CON_TURNO,
            estado=EstadoTicket.FINALIZADO,
        )
        Ticket.objects.filter(pk=t_ayer.pk).update(fecha_hora_admision=ayer)

        # Crear 55 tickets hoy (> PAGE_SIZE=50) para verificar que all_today=true no pagina
        for i in range(1, 56):
            Ticket.objects.create(
                num_totem=f'Ext-{i:02d}',
                personal_admision=self.admision,
                paciente=self.paciente1,
                clasificacion_triage=ClasificacionTriage.EXTRACCION_CON_TURNO,
                estado=EstadoTicket.PENDIENTE,
            )

        self.client.force_authenticate(user=self.admision)
        resp = self.client.get('/app/tickets/?fecha=hoy&all_today=true')
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertIsInstance(resp.data, list)
        self.assertEqual(len(resp.data), 55)
        totems = [item['num_totem'] for item in resp.data]
        self.assertNotIn('Ext-99', totems)
