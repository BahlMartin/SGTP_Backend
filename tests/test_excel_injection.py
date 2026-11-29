"""
Pruebas de Fase 4: Mitigación de Excel/Formula Injection en exportaciones .xlsx
y verificación de que PDF no recibe prefijo apóstrofe.
"""
import io
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from openpyxl import load_workbook
from rest_framework.test import APIClient

from app.models.audit import AccionAuditoria, CategoriaAuditoria, EventoAuditoria, ResultadoAuditoria
from app.models.user import RolPersonal
from app.services.reports.excel import ReportExcelGenerator, sanear_celda
from app.services.reports.pdf import ReportPdfGenerator
from app.services.reports.report_facade import ReportFacade


Personal = get_user_model()


class ExcelInjectionTests(TestCase):
    def setUp(self):
        self.admin = Personal.objects.create_user(
            email='admin.excel@hospital.local',
            password='Password123!',
            nombre='Admin',
            apellidos='Excel',
            dni='99887766',
            rol=RolPersonal.ADMIN,
        )

    def test_sanear_celda_neutraliza_formulas_y_preserva_numeros(self):
        self.assertEqual(sanear_celda('=cmd()'), "'=cmd()")
        self.assertEqual(sanear_celda('+1+1'), "'+1+1")
        self.assertEqual(sanear_celda('-2+3'), "'-2+3")
        self.assertEqual(sanear_celda('@SUM(A1:A2)'), "'@SUM(A1:A2)")
        self.assertEqual(sanear_celda('\t=1'), "'\t=1")
        self.assertEqual(sanear_celda('\r=1'), "'\r=1")
        self.assertEqual(sanear_celda('  =cmd()'), "'  =cmd()")
        # Números puros intactos
        self.assertEqual(sanear_celda(-5), -5)
        self.assertEqual(sanear_celda(12.5), 12.5)
        self.assertEqual(sanear_celda('Texto normal'), 'Texto normal')

    def test_excel_report_generator_sanea_celdas_tabla(self):
        from openpyxl import Workbook

        wb = Workbook()
        ws = wb.active
        ReportExcelGenerator._agregar_tabla(
            ws,
            fila_inicio=1,
            encabezados=['Col1', 'Col2', 'Num'],
            filas_datos=[
                ['=HYPERLINK("http://evil")', '@SUM(1,2)', -10],
            ],
        )
        self.assertEqual(ws.cell(row=2, column=1).value, '\'=HYPERLINK("http://evil")')
        self.assertEqual(ws.cell(row=2, column=2).value, "'@SUM(1,2)")
        self.assertEqual(ws.cell(row=2, column=3).value, -10)

    def test_exportar_auditoria_excel_sanea_inyeccion(self):
        EventoAuditoria.objects.create(
            usuario=self.admin,
            categoria=CategoriaAuditoria.ACCESO,
            accion=AccionAuditoria.LOGIN_EXITOSO,
            resultado=ResultadoAuditoria.EXITO,
            descripcion='+1+1',
            metadata={'formula': '=cmd("calc")'},
            ip='127.0.0.1',
            ip_confiable=True,
        )

        client = APIClient()
        client.force_authenticate(user=self.admin)
        resp = client.get('/app/auditoria/exportar/')
        self.assertEqual(resp.status_code, 200)

        wb = load_workbook(io.BytesIO(resp.content))
        ws = wb.active
        todos_valores = [celda for fila in ws.iter_rows(values_only=True) for celda in fila]
        self.assertIn("'+1+1", todos_valores)

    def test_pdf_no_antepone_apostrofe_a_texto(self):
        hoy = timezone.localdate()
        metricas = ReportFacade.consolidar_metricas_diarias(hoy, hoy)
        metricas['obras_sociales'] = [{'obra_social': '=OSDE', 'cantidad': 1, 'porcentaje': 100.0}]
        with patch('app.services.reports.pdf.SimpleDocTemplate.build') as mock_build:
            ReportPdfGenerator.generar(metricas)
            self.assertTrue(mock_build.called)
            story = mock_build.call_args[0][0]
            # Verificar que ningún Paragraph/Table en story contenga "'=OSDE"
            serializado = repr(story)
            self.assertNotIn("'=OSDE", serializado)
