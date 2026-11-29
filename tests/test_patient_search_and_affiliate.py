"""
Tests de Integración y Dominio para:
- Búsqueda GET unificada de pacientes (/app/patients/buscar/ y ?search=).
- Obligatoriedad y normalización compuesta del N° de afiliado (num_obra_social).
- Preservación intacta de Field-Level Encryption (FLE Fernet) en BD.
"""
from django.db import connection
from django.test import TestCase
from rest_framework import status
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIClient

from app.models.patient import Paciente
from app.models.user import Personal, RolPersonal
from app.schemas.patient import PacienteSerializer
from app.services.patient_service import PatientService


class PatientSearchAndAffiliateTestCase(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.admision_user = Personal.objects.create_user(
            email='admision_search@hospital.local',
            password='Password123!',
            nombre='Laura',
            apellidos='Mendez',
            dni=20111222,
            rol=RolPersonal.ADMISION,
        )
        self.secretaria_user = Personal.objects.create_user(
            email='secretaria_search@hospital.local',
            password='Password123!',
            nombre='Sofia',
            apellidos='Rios',
            dni=20333444,
            rol=RolPersonal.SECRETARIA,
        )
        self.jefa_user = Personal.objects.create_user(
            email='jefa_search@hospital.local',
            password='Password123!',
            nombre='Elena',
            apellidos='Gomez',
            dni=20555666,
            rol=RolPersonal.JEFA,
        )

        self.p1 = Paciente.objects.create(
            dni=43889635,
            obra_social='OSDE',
            num_obra_social='34567-00',
            nombre='Marcos',
            apellidos='Gomez',
        )
        self.p2 = Paciente.objects.create(
            dni=43881111,
            obra_social='Swiss Medical',
            num_obra_social='34567-01',
            nombre='Lucia',
            apellidos='Fernandez',
        )
        self.p3 = Paciente.objects.create(
            dni=30123456,
            obra_social='IOMA',
            num_obra_social='34567-10',
            nombre='Pedro',
            apellidos='Alvarez',
        )

    def test_normalizar_num_afiliado_compuesto(self):
        self.assertEqual(PatientService.normalizar_num_afiliado('148992322'), '148992322-00')
        self.assertEqual(PatientService.normalizar_num_afiliado('18434291'), '18434291-00')
        self.assertEqual(PatientService.normalizar_num_afiliado('123'), '123-00')
        self.assertEqual(PatientService.normalizar_num_afiliado('4522710300'), '45227103-00')
        self.assertEqual(PatientService.normalizar_num_afiliado('32156421000'), '321564210-00')
        self.assertEqual(PatientService.normalizar_num_afiliado('34567-'), '34567-00')
        self.assertEqual(PatientService.normalizar_num_afiliado('34567-1'), '34567-01')
        self.assertEqual(PatientService.normalizar_num_afiliado(' 34567 - 0 '), '34567-00')
        self.assertEqual(PatientService.normalizar_num_afiliado('34567-00'), '34567-00')
        self.assertEqual(PatientService.normalizar_num_afiliado('   '), '')
        self.assertEqual(PatientService.normalizar_num_afiliado(None), '')

        with self.assertRaises(ValidationError):
            PatientService.normalizar_num_afiliado('   ', required=True)

    def test_num_obra_social_siempre_obligatorio_en_serializer_y_servicio(self):
        self.client.force_authenticate(user=self.admision_user)

        # POST /app/patients/ con num_obra_social vacío o espacios debe fallar 400
        for invalid_afiliado in ['', '   ']:
            resp = self.client.post(
                '/app/patients/',
                {
                    'dni': 41999888,
                    'obra_social': 'OSDE',
                    'num_obra_social': invalid_afiliado,
                    'nombre': 'Ana',
                    'apellidos': 'Lopez',
                },
                format='json',
            )
            self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)

        # POST sin num_obra_social debe fallar 400
        resp_missing = self.client.post(
            '/app/patients/',
            {
                'dni': 41999889,
                'obra_social': 'OSDE',
                'nombre': 'Ana',
                'apellidos': 'Lopez',
            },
            format='json',
        )
        self.assertEqual(resp_missing.status_code, status.HTTP_400_BAD_REQUEST)

        # Service validar_consistencia y resolver_o_crear rechazan vacío
        with self.assertRaises(ValidationError):
            PatientService.validar_consistencia_afiliado_y_dni(dni=41999888, num_obra_social='')

        with self.assertRaises(ValidationError):
            PatientService.resolver_o_crear_paciente_para_ticket({
                'dni': 41999888,
                'obra_social': 'OSDE',
                'num_obra_social': '   ',
                'nombre': 'Ana',
                'apellidos': 'Lopez',
            })

    def test_alta_paciente_normaliza_afiliado_y_preserva_fle(self):
        self.client.force_authenticate(user=self.admision_user)
        resp = self.client.post(
            '/app/patients/',
            {
                'dni': 42555666,
                'obra_social': 'OSDE',
                'num_obra_social': '99887-2',
                'nombre': 'Valeria',
                'apellidos': 'Suarez',
            },
            format='json',
        )
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED)
        self.assertEqual(resp.data['num_obra_social'], '99887-02')

        # Verificar cifrado FLE en BD
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT num_obra_social FROM sgtp_paciente WHERE id_paciente = %s",
                [resp.data['id_paciente']],
            )
            raw_afiliado = cursor.fetchone()[0]
        self.assertNotEqual(raw_afiliado, '99887-02')
        self.assertTrue(raw_afiliado.startswith('gAAAAA'))

        # Consistencia con mismo DNI y equivalente no normalizado '99887-2' debe pasar
        PatientService.validar_consistencia_afiliado_y_dni(
            dni=42555666,
            num_obra_social='99887-2',
        )

    def test_serializer_rechaza_patch_afiliado_vacio(self):
        serializer = PacienteSerializer(
            instance=self.p1,
            data={'num_obra_social': '   '},
            partial=True,
        )
        self.assertFalse(serializer.is_valid())
        self.assertIn('num_obra_social', serializer.errors)

    def test_buscar_get_parcial_digito_a_digito_sin_404(self):
        self.client.force_authenticate(user=self.admision_user)

        for query in ['', '4', '43', '4388', '43889635']:
            resp = self.client.get('/app/patients/buscar/', {'q': query, 'scope': 'dni'})
            self.assertEqual(resp.status_code, status.HTTP_200_OK)
            self.assertIn('results', resp.data)
            self.assertIn('count', resp.data)

        # Parcial '4388' encuentra a p1 y p2
        resp_partial = self.client.get('/app/patients/buscar/', {'q': '4388', 'scope': 'dni'})
        self.assertEqual(resp_partial.status_code, status.HTTP_200_OK)
        dnis = [item['dni'] for item in resp_partial.data['results']]
        self.assertEqual(set(dnis), {43889635, 43881111})

        # Inexistente devuelve 200 vacío, nunca 404
        resp_empty = self.client.get('/app/patients/buscar/', {'q': '99999999', 'scope': 'all'})
        self.assertEqual(resp_empty.status_code, status.HTTP_200_OK)
        self.assertEqual(resp_empty.data['count'], 0)
        self.assertEqual(resp_empty.data['results'], [])

    def test_buscar_get_scope_dni_vs_all_y_exact(self):
        # Secretaria NO tiene acceso a /patients/buscar/ (Matriz Q4)
        self.client.force_authenticate(user=self.secretaria_user)
        resp_sec = self.client.get('/app/patients/buscar/', {'q': '34567', 'scope': 'dni'})
        self.assertEqual(resp_sec.status_code, status.HTTP_403_FORBIDDEN)

        self.client.force_authenticate(user=self.admision_user)

        # scope=dni NO busca en num_obra_social
        resp_dni_only = self.client.get('/app/patients/buscar/', {'q': '34567', 'scope': 'dni'})
        self.assertEqual(resp_dni_only.status_code, status.HTTP_200_OK)
        self.assertEqual(resp_dni_only.data['count'], 0)

        # scope=dni&exact=true solo devuelve match exacto
        resp_exact_partial = self.client.get(
            '/app/patients/buscar/',
            {'q': '4388', 'scope': 'dni', 'exact': 'true'},
        )
        self.assertEqual(resp_exact_partial.status_code, status.HTTP_200_OK)
        self.assertEqual(resp_exact_partial.data['count'], 0)

        resp_exact_full = self.client.get(
            '/app/patients/buscar/',
            {'q': '43889635', 'scope': 'dni', 'exact': 'true'},
        )
        self.assertEqual(resp_exact_full.status_code, status.HTTP_200_OK)
        self.assertEqual(resp_exact_full.data['count'], 1)
        self.assertEqual(resp_exact_full.data['results'][0]['dni'], 43889635)

    def test_buscar_get_afiliado_con_y_sin_guion_en_fle(self):
        self.client.force_authenticate(user=self.admision_user)

        # '34567' encuentra los 3 pacientes
        resp_base = self.client.get('/app/patients/buscar/', {'q': '34567', 'scope': 'all'})
        self.assertEqual(resp_base.status_code, status.HTTP_200_OK)
        self.assertEqual(resp_base.data['count'], 3)

        # '34567-00' y '3456700' y '-00' encuentran p1 ('34567-00')
        for q_val in ['34567-00', '3456700', '-00']:
            resp = self.client.get('/app/patients/buscar/', {'q': q_val, 'scope': 'all'})
            self.assertEqual(resp.status_code, status.HTTP_200_OK)
            dnis = [item['dni'] for item in resp.data['results']]
            self.assertIn(43889635, dnis, msg=f"Falló búsqueda scope=all para '{q_val}'")

        # '34567-1' encuentra tanto p2 ('34567-01', exacto tras normalizar) como p3 ('34567-10', prefijo raw)
        resp_short = self.client.get('/app/patients/buscar/', {'q': '34567-1', 'scope': 'all'})
        self.assertEqual(resp_short.status_code, status.HTTP_200_OK)
        dnis_short = [item['dni'] for item in resp_short.data['results']]
        self.assertEqual(dnis_short[0], 43881111)  # p2 ('34567-01') primero por match exacto normalizado
        self.assertIn(30123456, dnis_short)        # p3 ('34567-10') incluido como prefijo

    def test_list_con_parametro_search_y_legacy_buscar_por_dni(self):
        # Listado general GET /app/patients/ reservado a Jefa/Admin
        self.client.force_authenticate(user=self.admision_user)
        resp_adm_list = self.client.get('/app/patients/', {'search': '3456700'})
        self.assertEqual(resp_adm_list.status_code, status.HTTP_403_FORBIDDEN)

        self.client.force_authenticate(user=self.jefa_user)
        resp_list = self.client.get('/app/patients/', {'search': '3456700'})
        self.assertEqual(resp_list.status_code, status.HTTP_200_OK)
        self.assertEqual(resp_list.data['count'], 1)
        self.assertEqual(resp_list.data['results'][0]['dni'], 43889635)

        # Legacy POST /buscar-por-dni/ sigue funcionando para Admisión
        self.client.force_authenticate(user=self.admision_user)
        resp_legacy_ok = self.client.post('/app/patients/buscar-por-dni/', {'dni': 43889635}, format='json')
        self.assertEqual(resp_legacy_ok.status_code, status.HTTP_200_OK)
        self.assertEqual(resp_legacy_ok.data['dni'], 43889635)

        resp_legacy_404 = self.client.post('/app/patients/buscar-por-dni/', {'dni': 99999999}, format='json')
        self.assertEqual(resp_legacy_404.status_code, status.HTTP_404_NOT_FOUND)
