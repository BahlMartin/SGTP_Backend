"""
Suite de pruebas de seguridad para Fase 3 — Pipeline OCR / IA (O1-O9, Q2, Q3, Q5, Q6).
"""
import base64
import hashlib
import io
import logging
import struct
from unittest.mock import MagicMock, patch

from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import TestCase, override_settings
from rest_framework import status
from rest_framework.test import APIClient

from auditlog.models import LogEntry
from app.core.image_validation import ImageValidationError, validar_data_url
from app.core.logging_filters import SecretRedactionFilter
from app.models.audit import AccionAuditoria, EventoAuditoria
from app.models.studies import (
    CalibracionComparadorVisual,
    CoocurrenciaEstudio,
    EstudioAliasAprendido,
    Estudios,
    PerfilEstudioPatron,
    RecorteImagenEstudio,
)
from app.models.user import Personal, RolPersonal
from app.services.ocr_service import OCRIntegrationService
from app.services.ocr_visual_matcher import VisualMatcherService


def _make_1x1_png_bytes() -> bytes:
    """Genera un PNG válido 1x1 píxel."""
    return base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
    )


def _make_1x1_png_dataurl(vhash: str = "") -> str:
    b64 = base64.b64encode(_make_1x1_png_bytes()).decode("ascii")
    if vhash:
        return f"data:image/png;vhash={vhash};base64,{b64}"
    return f"data:image/png;base64,{b64}"


def _make_1x1_webp_dataurl(vhash: str = "") -> str:
    b64 = "UklGRh4AAABXRUJQVlA4TBEAAAAvAAAAAAfQ//73v/+BiOh/AAA="
    if vhash:
        return f"data:image/webp;vhash={vhash};base64,{b64}"
    return f"data:image/webp;base64,{b64}"


class OCRSecurityTestCase(TestCase):
    def setUp(self):
        cache.clear()
        VisualMatcherService.limpiar_cache()
        self.admision = Personal.objects.create_user(
            dni="77001001",
            matricula="MP-OCR1",
            email="adm.ocrsec@hospital.local",
            password="PasswordSeguro123!",
            nombre="Lucia",
            apellidos="Mendez",
            rol=RolPersonal.ADMISION,
        )
        self.jefa = Personal.objects.create_user(
            dni="77001002",
            matricula="MP-OCR2",
            email="jefa.ocrsec@hospital.local",
            password="PasswordSeguro123!",
            nombre="Laura",
            apellidos="Gomez",
            rol=RolPersonal.JEFA,
        )
        self.admin = Personal.objects.create_user(
            dni="77001003",
            matricula="MP-OCR3",
            email="admin.ocrsec@hospital.local",
            password="PasswordSeguro123!",
            nombre="Carlos",
            apellidos="Admin",
            rol=RolPersonal.ADMIN,
        )
        self.estudio_hemo = Estudios.objects.create(
            codigo_practica="SEC-HEMO",
            nombre="Hemograma Completo",
            tipo_muestra="edta",
            activo=True,
        )
        self.estudio_gluc = Estudios.objects.create(
            codigo_practica="SEC-GLUC",
            nombre="Glucemia",
            tipo_muestra="suero",
            activo=True,
        )
        CalibracionComparadorVisual.objects.update_or_create(
            id=1, defaults={"entrenamiento_habilitado": True}
        )

    @override_settings(
        OCR_VISION_ENABLED=True,
        OCR_VISION_API_KEY="AIzaSySecretKeyNeverInUrlOrLogs",
        OCR_VISION_MODEL="gemini-3.1-flash-lite",
        OCR_VISION_RETRY_DELAY_SECONDS=0,
    )
    @patch("requests.post")
    def test_gemini_api_key_en_header_y_redaccion_logs(self, mock_post):
        """O1: API key se envía en x-goog-api-key (nunca ?key= en URL) y nunca aparece en logs."""
        import requests as req_lib

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "candidates": [{"content": {"parts": [{"text": '{"resultados": []}'}]}}]
        }
        mock_post.return_value = mock_resp

        raw, err, _ = OCRIntegrationService._llamar_gemini_vision(
            parts=[{"text": "hola"}]
        )
        self.assertEqual(err, "")
        called_url = mock_post.call_args.args[0]
        called_headers = mock_post.call_args.kwargs.get("headers", {})
        self.assertNotIn("key=", called_url)
        self.assertNotIn("AIzaSySecretKeyNeverInUrlOrLogs", called_url)
        self.assertEqual(called_headers.get("x-goog-api-key"), "AIzaSySecretKeyNeverInUrlOrLogs")

        # Simular RequestException con secreto en el mensaje de excepción
        mock_post.side_effect = req_lib.exceptions.ConnectionError(
            "Failed https://api?key=AIzaSySecretKeyNeverInUrlOrLogs Bearer supersecret"
        )
        with self.assertLogs("app.services.ocr_service", level="WARNING") as cm:
            _, err2, _ = OCRIntegrationService._llamar_gemini_vision(parts=[{"text": "hola"}])
        self.assertTrue(err2)
        joined_logs = "\n".join(cm.output)
        self.assertNotIn("AIzaSySecretKeyNeverInUrlOrLogs", joined_logs)
        self.assertNotIn("supersecret", joined_logs)

        # Verificar SecretRedactionFilter directamente
        flt = SecretRedactionFilter()
        rec = logging.LogRecord(
            name="test",
            level=logging.WARNING,
            pathname=__file__,
            lineno=1,
            msg="Error %s",
            args=("https://x?key=MYSECRET Bearer MYTOKEN",),
            exc_info=None,
        )
        flt.filter(rec)
        formatted = rec.getMessage()
        self.assertNotIn("MYSECRET", formatted)
        self.assertNotIn("MYTOKEN", formatted)
        self.assertIn("[REDACTED]", formatted)

    @override_settings(
        OCR_VISION_ENABLED=False,
        OCR_VISION_API_KEY="test-key",
    )
    @patch("requests.post")
    def test_ocr_vision_enabled_false_bloquea_bypass_y_parseo_booleano(self, mock_post):
        """O2: OCR_VISION_ENABLED=False bloquea usar_vision_ia='true'/'false' y capa de servicio."""
        client = APIClient()
        client.force_authenticate(user=self.admision)

        # Bypass via /escanear-receta/ con usar_vision_ia="true"
        resp = client.post(
            "/app/ocr/escanear-receta/",
            {
                "textos": ["[Manuscrito a revisar]"],
                "recortes_imagen": [_make_1x1_webp_dataurl()],
                "usar_vision_ia": "true",
            },
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        mock_post.assert_not_called()

        # /interpretar-recortes/ con OCR_VISION_ENABLED=False -> 403
        resp_ia = client.post(
            "/app/ocr/interpretar-recortes/",
            {"imagen_contextual": _make_1x1_png_dataurl()},
            format="json",
        )
        self.assertEqual(resp_ia.status_code, status.HTTP_403_FORBIDDEN)
        mock_post.assert_not_called()

        # Capa de servicio directa también bloqueada
        res_ctx = OCRIntegrationService.interpretar_receta_contextual(_make_1x1_png_dataurl())
        self.assertIn("deshabilitada", res_ctx["error_ia"].lower())
        self.assertEqual(
            OCRIntegrationService.interpretar_recortes_seleccionados(
                [{"indice": 0, "imagen_recorte": _make_1x1_webp_dataurl()}]
            ),
            [],
        )
        mock_post.assert_not_called()

    @override_settings(
        OCR_VISION_ENABLED=True,
        OCR_VISION_API_KEY="test-key",
        OCR_VISION_MODEL="gemini-3.1-flash-lite,gemini-3.5-flash-lite",
        OCR_VISION_RETRY_DELAY_SECONDS=0,
        OCR_IA_DAILY_LIMIT_POR_USUARIO=1,
    )
    @patch("requests.post")
    def test_circuit_breaker_429_cupo_diario_y_auditoria_sin_imagen(self, mock_post):
        """Circuit breaker 60s en cascada 429, cupo diario por usuario y AuditService sin imágenes."""
        resp_429 = MagicMock()
        resp_429.status_code = 429
        mock_post.return_value = resp_429

        # 1ra llamada: todos los modelos fallan con 429 -> activa circuit breaker
        _, err, _ = OCRIntegrationService._llamar_gemini_vision(parts=[{"text": "x"}])
        self.assertIn("429", err)
        calls_before = mock_post.call_count
        self.assertEqual(calls_before, 2)

        # 2da llamada inmediata: bloqueada por circuit breaker sin tocar requests.post
        _, err_cb, _ = OCRIntegrationService._llamar_gemini_vision(parts=[{"text": "x"}])
        self.assertIn("circuit breaker", err_cb.lower())
        self.assertEqual(mock_post.call_count, calls_before)

        # Limpiar circuit breaker y probar cupo diario + AuditService en endpoint
        cache.clear()
        resp_ok = MagicMock()
        resp_ok.status_code = 200
        resp_ok.json.return_value = {
            "candidates": [{"content": {"parts": [{"text": '{"resultados": [], "renglones_nuevos": []}'}]}}]
        }
        mock_post.return_value = resp_ok

        client = APIClient()
        client.force_authenticate(user=self.admision)
        ctx_img = _make_1x1_png_dataurl()
        with self.captureOnCommitCallbacks(execute=True):
            r1 = client.post(
                "/app/ocr/interpretar-recortes/",
                {"imagen_contextual": ctx_img},
                format="json",
            )
        self.assertEqual(r1.status_code, status.HTTP_200_OK)

        ev = EventoAuditoria.objects.filter(accion=AccionAuditoria.RECETA_ESCANEADA).order_by("-id").first()
        self.assertTrue(ev.metadata.get("enviado_a_ia"))
        self.assertEqual(ev.metadata.get("proveedor"), "gemini")
        self.assertEqual(ev.metadata.get("n_imagenes"), 1)
        self.assertEqual(ev.metadata.get("sha256_imagen"), hashlib.sha256(ctx_img.encode("utf-8")).hexdigest())
        self.assertNotIn("data:image/", str(ev.metadata))

        # 2da llamada mismo día supera cupo diario (=1) -> 429
        r2 = client.post(
            "/app/ocr/interpretar-recortes/",
            {"imagen_contextual": ctx_img},
            format="json",
        )
        self.assertEqual(r2.status_code, status.HTTP_429_TOO_MANY_REQUESTS)

    def test_validacion_imagen_bomba_descompresion_webp_falso_vhash_y_redos(self):
        """O5/O7: Rechaza bomba PNG, WebP falso, SVG y payload largo antes de cv2.imdecode; acepta vhash válido."""
        # 1. Bomba de descompresión PNG (IHDR 50000x50000 en payload minúsculo)
        ihdr_data = struct.pack(">IIBBBBB", 50000, 50000, 8, 2, 0, 0, 0)
        ihdr_chunk = struct.pack(">I", 13) + b"IHDR" + ihdr_data + b"\x00\x00\x00\x00"
        bomb_png = b"\x89PNG\r\n\x1a\n" + ihdr_chunk
        bomb_url = "data:image/png;base64," + base64.b64encode(bomb_png).decode("ascii")

        with self.assertRaises(ImageValidationError):
            validar_data_url(bomb_url)

        with patch("app.services.ocr_visual_matcher.cv2.imdecode") as mock_imdecode:
            res = VisualMatcherService.preparar_recorte(bomb_url)
            self.assertIsNone(res)
            mock_imdecode.assert_not_called()

        # 2. WebP falso (magic bytes inválidos) y SVG rechazados antes de cv2.imdecode
        fake_webp = "data:image/webp;base64," + base64.b64encode(b"NOT_A_WEBP_FILE_1234567890123456").decode("ascii")
        svg_url = "data:image/svg+xml;base64," + base64.b64encode(b"<svg></svg>").decode("ascii")
        with patch("app.services.ocr_visual_matcher.cv2.imdecode") as mock_imdecode:
            self.assertIsNone(VisualMatcherService.preparar_recorte(fake_webp))
            self.assertIsNone(VisualMatcherService.preparar_recorte(svg_url))
            mock_imdecode.assert_not_called()

        # 3. ;vhash= válido aceptado y payload > max_len rechazado (anti-ReDoS)
        valid_vhash_url = _make_1x1_png_dataurl(vhash="a5a55a5af0f00f0f28")
        mime, _, w, h = validar_data_url(valid_vhash_url)
        self.assertEqual((mime, w, h), ("image/png", 1, 1))

        with self.assertRaises(ImageValidationError):
            validar_data_url("data:image/png;base64," + ("A" * 200_000), max_len=100_000)

    def test_fernet_cifrado_en_sql_crudo_y_ausencia_en_auditlog(self):
        """Q5: imagen_muestra cifrada con Fernet en SQL crudo, SHA-256 indexado, sin PHI/imágenes en auditlog."""
        crop = _make_1x1_webp_dataurl(vhash="1234567890abcdef18")
        sha_expected = hashlib.sha256(crop.encode("utf-8")).hexdigest()

        rec = RecorteImagenEstudio.objects.create(
            firma_visual="1234567890abcdef18",
            texto_detectado="Glucemia",
            imagen_muestra=crop,
            estado_revision="APROBADO",
        )
        self.assertEqual(rec.imagen_sha256, sha_expected)

        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT imagen_muestra, imagen_sha256 FROM sgtp_recortes_imagen WHERE id = %s",
                [rec.id],
            )
            raw_img, raw_sha = cursor.fetchone()

        self.assertTrue(raw_img.startswith("gAAAAA"))
        self.assertNotIn("data:image/", raw_img)
        self.assertEqual(raw_sha, sha_expected)

        rec_reloaded = RecorteImagenEstudio.objects.get(imagen_sha256=sha_expected)
        self.assertEqual(rec_reloaded.imagen_muestra, crop)

        # Verificar que auditlog no registró el DataURL de imagen
        logs = LogEntry.objects.filter(object_pk=str(rec.id))
        for entry in logs:
            self.assertNotIn("data:image/", str(entry.changes))

    def test_moderacion_pendiente_exclusiva_admin_y_proteccion_es_oficial(self):
        """Q3: Admision/Jefa crean en PENDIENTE (no activo); Jefa rechazada (403) al moderar; Admin aprueba; es_oficial protegido."""
        oficial = PerfilEstudioPatron.objects.create(
            nombre_perfil="Perfil Oficial Rutina",
            disparadores=["rutina oficial"],
            estudios_ids=[self.estudio_hemo.id, self.estudio_gluc.id],
            es_oficial=True,
            estado_revision="APROBADO",
        )
        est_extra = Estudios.objects.create(
            codigo_practica="SEC-ORINA",
            nombre="Orina Completa",
            tipo_muestra="orina",
            activo=True,
        )

        client = APIClient()
        client.force_authenticate(user=self.admision)
        crop = _make_1x1_webp_dataurl(vhash="abcdef123456789012")

        # 1. Admision envía retroalimentación -> queda PENDIENTE y no altera patrón oficial
        fb = client.post(
            "/app/ocr/retroalimentar/",
            {
                "renglones_confirmados": [
                    {
                        "texto": "glucosa nueva",
                        "estudios_ids": [self.estudio_gluc.id],
                        "imagen_muestra": crop,
                    },
                    {
                        "texto": "rutina oficial",
                        "estudios_ids": [self.estudio_hemo.id, self.estudio_gluc.id, est_extra.id],
                    },
                ],
                "estudios_confirmados_ids": [self.estudio_hemo.id, est_extra.id],
            },
            format="json",
        )
        self.assertEqual(fb.status_code, status.HTTP_200_OK)

        alias_pend = EstudioAliasAprendido.objects.get(texto_patron="glucosa nueva")
        self.assertEqual(alias_pend.estado_revision, "PENDIENTE")

        oficial.refresh_from_db()
        self.assertEqual(sorted(oficial.estudios_ids), sorted([self.estudio_hemo.id, self.estudio_gluc.id]))
        self.assertEqual(oficial.disparadores, ["rutina oficial"])

        # Antes de aprobar, 'glucosa nueva' NO debe activar MEMORIA_APRENDIDA
        scan_pre = client.post(
            "/app/ocr/escanear-receta/",
            {"textos": ["glucosa nueva"]},
            format="json",
        )
        self.assertEqual(scan_pre.status_code, status.HTTP_200_OK)
        origenes_pre = {r.get("origen_deteccion") for r in scan_pre.json()["renglones"][0]["recomendados"]}
        self.assertNotIn("MEMORIA_APRENDIDA", origenes_pre)

        # 2. Jefa NO puede aprobar pendientes (403)
        client.force_authenticate(user=self.jefa)
        r_jefa_get = client.get("/app/ocr/moderacion/")
        self.assertEqual(r_jefa_get.status_code, status.HTTP_403_FORBIDDEN)
        r_jefa_post = client.post(
            "/app/ocr/moderacion/",
            {"tipo": "alias", "id": alias_pend.id, "accion": "aprobar"},
            format="json",
        )
        self.assertEqual(r_jefa_post.status_code, status.HTTP_403_FORBIDDEN)

        # 3. Admin SÍ aprueba -> queda APROBADO y activo en escaneo
        client.force_authenticate(user=self.admin)
        r_admin_post = client.post(
            "/app/ocr/moderacion/",
            {"tipo": "alias", "id": alias_pend.id, "accion": "aprobar"},
            format="json",
        )
        self.assertEqual(r_admin_post.status_code, status.HTTP_200_OK)
        alias_pend.refresh_from_db()
        self.assertEqual(alias_pend.estado_revision, "APROBADO")

        scan_post = client.post(
            "/app/ocr/escanear-receta/",
            {"textos": ["glucosa nueva"]},
            format="json",
        )
        origenes_post = {r.get("origen_deteccion") for r in scan_post.json()["renglones"][0]["recomendados"]}
        self.assertIn("MEMORIA_APRENDIDA", origenes_post)

    def test_caps_listas_ssrf_urls_y_modo_legado_o8(self):
        """O7/O8: Topes de listas en schemas/ocr.py, validación SSRF URLs y modelo IA, y modo legado O8."""
        client = APIClient()
        client.force_authenticate(user=self.admision)

        # Tope MAX_TEXTOS=60
        r_many = client.post(
            "/app/ocr/escanear-receta/",
            {"textos": ["Glucemia"] * 61},
            format="json",
        )
        self.assertEqual(r_many.status_code, status.HTTP_400_BAD_REQUEST)

        # Tope MAX_ESTUDIOS_CONFIRMACION=40
        r_est = client.post(
            "/app/ocr/retroalimentar/",
            {"estudios_confirmados_ids": list(range(1, 42))},
            format="json",
        )
        self.assertEqual(r_est.status_code, status.HTTP_400_BAD_REQUEST)

        # Validación de modelo IA y URLs SSRF
        with override_settings(OCR_VISION_MODEL="../evil?key=1"):
            with self.assertRaises(ValidationError):
                OCRIntegrationService._resolver_modelos_gemini()

        with self.assertRaises(ValidationError):
            OCRIntegrationService._validar_url_servicio_ia("file:///etc/passwd", "OCR_SERVICE_URL")
        with self.assertRaises(ValidationError):
            OCRIntegrationService._validar_url_servicio_ia("http://169.254.169.254/latest", "OCR_SERVICE_URL")

        # Modo legado deshabilitado por defecto -> 403
        png_file = SimpleUploadedFile("secreto_paciente_juan.png", _make_1x1_png_bytes(), content_type="image/png")
        r_leg_off = client.post("/app/ocr/escanear-receta/", {"file": png_file})
        self.assertEqual(r_leg_off.status_code, status.HTTP_403_FORBIDDEN)

        # Modo legado habilitado: rechaza archivo falso y no guarda filename en AuditService
        with override_settings(OCR_LEGACY_UPLOAD_ENABLED=True):
            bad_file = SimpleUploadedFile("fake.png", b"NOT_A_PNG", content_type="image/png")
            r_leg_bad = client.post("/app/ocr/escanear-receta/", {"file": bad_file})
            self.assertEqual(r_leg_bad.status_code, status.HTTP_400_BAD_REQUEST)

            good_file = SimpleUploadedFile("receta_dni_12345678.png", _make_1x1_png_bytes(), content_type="image/png")
            with self.captureOnCommitCallbacks(execute=True):
                with patch("app.services.ocr_service.OCRIntegrationService.procesar_orden_medica_en_memoria", return_value=[]):
                    r_leg_ok = client.post("/app/ocr/escanear-receta/", {"file": good_file})
            self.assertEqual(r_leg_ok.status_code, status.HTTP_200_OK)
            ev_leg = EventoAuditoria.objects.filter(accion=AccionAuditoria.RECETA_ESCANEADA).order_by("-id").first()
            self.assertNotIn("archivo", ev_leg.metadata)
            self.assertNotIn("receta_dni_12345678", str(ev_leg.metadata))
