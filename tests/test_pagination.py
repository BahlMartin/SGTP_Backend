"""Pruebas de paginación relativa DRF para evitar fuga del dominio interno de Render."""
from django.test import TestCase
from rest_framework.test import APIClient, APIRequestFactory

from app.api.endpoints.audit import AuditoriaPagination
from app.core.pagination import RelativePageNumberPagination, to_relative_public_link
from app.models.studies import Estudios
from app.models.user import Personal, RolPersonal


class RelativePaginationTests(TestCase):
    def setUp(self):
        self.jefa = Personal.objects.create_user(
            dni="77009001",
            matricula="MP-PAG1",
            email="jefa.pag@hospital.local",
            password="PasswordSeguro123!",
            nombre="Elena",
            apellidos="Paz",
            rol=RolPersonal.JEFA,
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.jefa)

    def test_to_relative_public_link_rewrites_app_prefix_and_strips_host(self):
        self.assertIsNone(to_relative_public_link(None))
        self.assertEqual(
            to_relative_public_link("https://sgtp-backend-1.onrender.com/app/studies/?page=2"),
            "/api/studies/?page=2",
        )
        self.assertEqual(
            to_relative_public_link("https://sgtp-backend-1.onrender.com/app/audit/eventos/?page=3&page_size=25"),
            "/api/audit/eventos/?page=3&page_size=25",
        )
        self.assertEqual(
            to_relative_public_link("http://testserver/app/tickets/"),
            "/api/tickets/",
        )

    def test_studies_endpoint_returns_relative_api_pagination_links(self):
        Estudios.objects.bulk_create([
            Estudios(
                codigo_practica=f"PAG-{i:03d}",
                nombre=f"Estudio Paginado {i:03d}",
                tipo_muestra="suero",
                activo=True,
            )
            for i in range(55)
        ])

        res_p1 = self.client.get(
            "/app/studies/",
            HTTP_HOST="sgtp-backend-1.onrender.com",
        )
        self.assertEqual(res_p1.status_code, 200)
        self.assertEqual(res_p1.data["next"], "/api/studies/?page=2")
        self.assertIsNone(res_p1.data["previous"])
        self.assertNotIn("onrender.com", res_p1.data["next"])
        self.assertNotIn("/app/", res_p1.data["next"])

        res_p2 = self.client.get(
            "/app/studies/?page=2",
            HTTP_HOST="sgtp-backend-1.onrender.com",
        )
        self.assertEqual(res_p2.status_code, 200)
        self.assertIsNone(res_p2.data["next"])
        self.assertEqual(res_p2.data["previous"], "/api/studies/")

    def test_auditoria_pagination_inherits_relative_links(self):
        self.assertTrue(issubclass(AuditoriaPagination, RelativePageNumberPagination))
        factory = APIRequestFactory()
        Estudios.objects.bulk_create([
            Estudios(
                codigo_practica=f"AUD-{i:03d}",
                nombre=f"Estudio Aud {i:03d}",
                tipo_muestra="suero",
                activo=True,
            )
            for i in range(5)
        ])
        from rest_framework.request import Request

        django_req = factory.get("/app/auditoria/eventos/?page=2&page_size=2", HTTP_HOST="sgtp-backend-1.onrender.com")
        paginator = AuditoriaPagination()
        page = paginator.paginate_queryset(Estudios.objects.order_by("id"), Request(django_req))
        self.assertEqual(len(page), 2)
        self.assertEqual(paginator.get_next_link(), "/api/auditoria/eventos/?page=3&page_size=2")
        self.assertEqual(paginator.get_previous_link(), "/api/auditoria/eventos/?page_size=2")
