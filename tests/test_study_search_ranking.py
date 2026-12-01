"""Pruebas de ordenamiento por relevancia en búsqueda de estudios (/studies/?search=...)."""
from django.test import TestCase
from rest_framework.test import APIClient

from app.models.studies import Estudios, PerfilEstudioPatron
from app.models.user import Personal, RolPersonal


class StudySearchRankingTests(TestCase):
    def setUp(self):
        self.admision = Personal.objects.create_user(
            dni="77009123",
            matricula="MP-SRCH1",
            email="admision.search@hospital.local",
            password="PasswordSeguro123!",
            nombre="Lucia",
            apellidos="Gomez",
            rol=RolPersonal.ADMISION,
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.admision)

        self.albumina = Estudios.objects.create(
            codigo_practica="ALB01",
            nombre="Albumina",
            tipo_muestra="suero",
            activo=True,
        )
        self.bilirrubina = Estudios.objects.create(
            codigo_practica="BIL01",
            nombre="Bilirrubina Total",
            tipo_muestra="suero",
            activo=True,
        )
        self.fal = Estudios.objects.create(
            codigo_practica="FAL01",
            nombre="Fosfatasa Alcalina",
            tipo_muestra="suero",
            activo=True,
        )
        self.got = Estudios.objects.create(
            codigo_practica="GOT01",
            nombre="GOT (AST)",
            tipo_muestra="suero",
            activo=True,
        )
        self.gpt = Estudios.objects.create(
            codigo_practica="GPT01",
            nombre="GPT (ALT)",
            tipo_muestra="suero",
            activo=True,
        )
        self.hepatograma = Estudios.objects.create(
            codigo_practica="HEP01",
            nombre="Hepatograma",
            tipo_muestra="suero",
            activo=True,
        )
        self.hepatograma_completo = Estudios.objects.create(
            codigo_practica="HEP02",
            nombre="Hepatograma Completo",
            tipo_muestra="suero",
            activo=True,
        )
        self.perfil_hepatograma = Estudios.objects.create(
            codigo_practica="HEP03",
            nombre="Perfil Hepatograma",
            tipo_muestra="suero",
            activo=True,
        )
        self.acido_lactico = Estudios.objects.create(
            codigo_practica="LAC01",
            nombre="Ácido Láctico",
            tipo_muestra="suero",
            activo=True,
        )

        PerfilEstudioPatron.objects.create(
            nombre_perfil="Batería Hepatograma",
            disparadores=["hepatograma"],
            estudios_ids=[
                self.albumina.id,
                self.bilirrubina.id,
                self.got.id,
                self.gpt.id,
                self.hepatograma.id,
            ],
            activo=True,
            estado_revision="APROBADO",
        )

    def test_exact_match_hepatograma_is_first_ahead_of_combo_studies(self):
        response = self.client.get("/app/studies/?search=hepatograma")
        self.assertEqual(response.status_code, 200)
        names = [item["nombre"] for item in response.data["results"]]
        self.assertEqual(names[0], "Hepatograma")
        self.assertEqual(names[1], "Hepatograma Completo")
        self.assertIn("Perfil Hepatograma", names)
        self.assertLess(names.index("Perfil Hepatograma"), names.index("Albumina"))
        self.assertLess(names.index("Perfil Hepatograma"), names.index("Bilirrubina Total"))
        self.assertLess(names.index("Perfil Hepatograma"), names.index("GOT (AST)"))
        self.assertLess(names.index("Perfil Hepatograma"), names.index("GPT (ALT)"))

    def test_prefix_search_hepato_prioritizes_hepatograma(self):
        response = self.client.get("/app/studies/?search=hepato")
        self.assertEqual(response.status_code, 200)
        names = [item["nombre"] for item in response.data["results"]]
        self.assertEqual(names[0], "Hepatograma")
        self.assertEqual(names[1], "Hepatograma Completo")

    def test_accent_insensitive_search_acido_lactico(self):
        response = self.client.get("/app/studies/?search=acido lactico")
        self.assertEqual(response.status_code, 200)
        names = [item["nombre"] for item in response.data["results"]]
        self.assertGreaterEqual(len(names), 1)
        self.assertEqual(names[0], "Ácido Láctico")
