"""
Controlador de Endpoints para Integración OCR, Memoria Adaptativa y Retroalimentación de Patrones.
"""
from django.db import transaction
from django.urls import path
from rest_framework.views import APIView
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework import status
from rest_framework.parsers import MultiPartParser, FormParser, JSONParser
from rest_framework.permissions import IsAuthenticated
from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from drf_spectacular.utils import extend_schema

from app.schemas.ocr import (
    RecetaUploadSerializer,
    OCRScanResponseSerializer,
    RetroalimentacionOCRSerializer,
    InterpretarRecortesRequestSerializer
)
from app.services.ocr_service import OCRIntegrationService
from app.models.studies import PerfilEstudioPatron, Estudios, CalibracionComparadorVisual
from app.models.audit import AccionAuditoria, ResultadoAuditoria
from app.core.permissions import IsAdmisionOrJefa, IsJefaRole
from app.services.audit_service import AuditService


class EscanearRecetaOCRView(APIView):
    """
    Endpoint dual para escaneo y mapeo de recetas médicas:
    1. Si recibe un payload JSON con 'textos' (extraídos en el frontend vía Tesseract.js),
       ejecuta el pipeline inteligente (Combos de Rutina por IDs, Memoria Adaptativa,
       Fuzzy Matching, Boosting Contextual y Sugerencias de Co-ocurrencia).
    2. Si recibe un archivo de imagen ('file' o 'imagen' multipart/form-data),
       lo procesa en memoria volátil consultando el servicio OCR interno.
    La imagen NUNCA se persiste en disco local (Cumplimiento PHI).
    """
    parser_classes = [JSONParser, MultiPartParser, FormParser]
    permission_classes = [IsAuthenticated, IsAdmisionOrJefa]
    serializer_class = RecetaUploadSerializer

    @extend_schema(request=RecetaUploadSerializer, responses={200: OCRScanResponseSerializer})
    def post(self, request: Request) -> Response:
        # 1. Modo Frontend OCR: Recepción de array de textos ya digitalizados
        textos = request.data.get('textos')
        firmas_visuales = request.data.get('firmas_visuales')
        recortes_imagen = request.data.get('recortes_imagen')
        usar_vision_ia = bool(request.data.get('usar_vision_ia', False))
        deduplicar_imagenes = bool(request.data.get('deduplicar_imagenes', False))
        if textos is not None:
            if not isinstance(textos, list):
                return Response(
                    {"error": "FORMATO_INVALIDO", "detail": "El campo 'textos' debe ser un array de cadenas de texto."},
                    status=status.HTTP_400_BAD_REQUEST
                )

            resultado = OCRIntegrationService.mapear_textos_con_estudios(
                textos,
                firmas_visuales=firmas_visuales if isinstance(firmas_visuales, list) else None,
                recortes_imagen=recortes_imagen if isinstance(recortes_imagen, list) else None,
                permitir_vision_ia=usar_vision_ia
            )
            if deduplicar_imagenes:
                OCRIntegrationService.deduplicar_imagenes_respuesta(resultado)
            combo = resultado.get('combo_detectado')
            msg_combo = f" [Batería detectada: {combo}]" if combo else ""

            AuditService.registrar_evento(
                accion=AccionAuditoria.RECETA_ESCANEADA,
                usuario=request.user,
                resultado=ResultadoAuditoria.EXITO,
                descripcion='Escaneo y análisis OCR de orden médica',
                metadata={
                    'estudios_detectados': resultado['total_sugerencias'],
                    'combo': combo or 'Ninguno',
                    'modo': 'frontend_client'
                },
                request=request
            )

            return Response(
                {
                    "mensaje": f"Mapeo léxico completado. Se detectaron {resultado['total_sugerencias']} estudios sugeridos.{msg_combo}",
                    "total_sugerencias": resultado['total_sugerencias'],
                    "combo_detectado": combo,
                    "sugerencias": resultado['sugerencias'],
                    "renglones": resultado.get('renglones', []),
                    "sugerencias_contextuales": resultado.get('sugerencias_contextuales', []),
                    "imagenes_recortes": resultado.get('imagenes_recortes', {})
                },
                status=status.HTTP_200_OK
            )

        # 2. Modo Backend OCR: Recepción de archivo binario multipart
        archivo = request.FILES.get('file') or request.FILES.get('imagen')
        if not archivo:
            return Response(
                {"error": "DATOS_REQUERIDOS", "detail": "Debe enviar un array 'textos' o un archivo de imagen en 'file'."},
                status=status.HTTP_400_BAD_REQUEST
            )

        content_type = getattr(archivo, 'content_type', '')
        if not (content_type.startswith('image/') or archivo.name.lower().endswith(('.jpg', '.jpeg', '.png'))):
            return Response(
                {"error": "FORMATO_INVALIDO", "detail": "El archivo proporcionado debe ser una imagen válida (JPG, PNG)."},
                status=status.HTTP_400_BAD_REQUEST
            )

        sugerencias = OCRIntegrationService.procesar_orden_medica_en_memoria(
            archivo_imagen=archivo,
            nombre_archivo=archivo.name
        )

        AuditService.registrar_evento(
            accion=AccionAuditoria.RECETA_ESCANEADA,
            usuario=request.user,
            resultado=ResultadoAuditoria.EXITO,
            descripcion='Escaneo y análisis OCR de orden médica',
            metadata={
                'estudios_detectados': len(sugerencias),
                'modo': 'backend_file',
                'archivo': archivo.name
            },
            request=request
        )

        return Response(
            {
                "mensaje": f"Procesamiento OCR completado. Se detectaron {len(sugerencias)} estudios sugeridos.",
                "total_sugerencias": len(sugerencias),
                "combo_detectado": None,
                "sugerencias": sugerencias,
                "sugerencias_contextuales": []
            },
            status=status.HTTP_200_OK
        )


class RetroalimentarOCRView(APIView):
    """
    Ingesta de Aprendizaje Activo (Human-in-the-Loop):
    Registra en segundo plano la confirmación de estudios para:
    1. Guardar abreviaturas corregidas en EstudioAliasAprendido.
    2. Actualizar o crear combos de rutina por IDs en PerfilEstudioPatron.
    3. Fortalecer la matriz de co-ocurrencia clínica (CoocurrenciaEstudio).
    """
    parser_classes = [JSONParser]
    permission_classes = [IsAuthenticated, IsAdmisionOrJefa]
    serializer_class = RetroalimentacionOCRSerializer

    @extend_schema(request=RetroalimentacionOCRSerializer)
    def post(self, request: Request) -> Response:
        serializer = self.serializer_class(data=request.data)
        if not serializer.is_valid():
            return Response(
                {"error": "DATOS_INVALIDOS", "detail": serializer.errors},
                status=status.HTTP_400_BAD_REQUEST
            )

        cfg = _obtener_configuracion_ocr()
        if not cfg.entrenamiento_habilitado:
            return Response(
                {
                    "success": True,
                    "entrenamiento_omitido": True,
                    "mensaje": "Modo entrenamiento deshabilitado por Jefatura; no se registraron cambios en el modelo OCR.",
                },
                status=status.HTTP_200_OK,
            )

        data = serializer.validated_data
        resultado = OCRIntegrationService.registrar_retroalimentacion(
            lineas_origen=data.get('lineas_origen', []),
            estudios_confirmados_ids=data.get('estudios_confirmados_ids', []),
            asociaciones_directas=data.get('asociaciones_directas', []),
            renglones_confirmados=data.get('renglones_confirmados', []),
            lineas_descartadas=data.get('lineas_descartadas', []),
            recortes_descartados=data.get('recortes_descartados', []),
            evaluaciones_trazos=data.get('evaluaciones_trazos', [])
        )

        AuditService.registrar_evento(
            accion=AccionAuditoria.OCR_CORREGIDO,
            usuario=request.user,
            resultado=ResultadoAuditoria.EXITO,
            descripcion='Corrección y retroalimentación activa de OCR',
            metadata={
                'estudios_confirmados': len(data.get('estudios_confirmados_ids', [])),
                'asociaciones_aprendidas': len(data.get('asociaciones_directas', [])),
                'renglones_confirmados': len(data.get('renglones_confirmados', [])),
                'lineas_descartadas': len(data.get('lineas_descartadas', [])),
                'trazos_evaluados_bien': resultado.get('trazos_evaluados_bien', 0),
                'trazos_evaluados_mal': resultado.get('trazos_evaluados_mal', 0),
                'pesos_calibrados': bool(resultado.get('pesos_calibrados', False)),
            },
            request=request
        )

        return Response(resultado, status=status.HTTP_200_OK)


class InterpretarRecortesIAView(APIView):
    """
    Endpoint bajo demanda de Admisión para interpretar la imagen contextual saneada
    de la receta (sin PHI ni firma médica) o recortes aislados heredados con Gemini IA.
    """
    parser_classes = [JSONParser]
    permission_classes = [IsAuthenticated, IsAdmisionOrJefa]
    serializer_class = InterpretarRecortesRequestSerializer

    @extend_schema(request=InterpretarRecortesRequestSerializer)
    def post(self, request: Request) -> Response:
        serializer = self.serializer_class(data=request.data)
        if not serializer.is_valid():
            return Response(
                {"error": "DATOS_INVALIDOS", "detail": serializer.errors},
                status=status.HTTP_400_BAD_REQUEST
            )

        data = serializer.validated_data
        imagen_contextual = data.get('imagen_contextual') or ''
        if imagen_contextual:
            contexto_renglones = data.get('contexto_renglones') or []
            res = OCRIntegrationService.interpretar_receta_contextual(
                imagen_contextual=imagen_contextual,
                contexto_renglones=contexto_renglones,
            )
            error_ia = res.get('error_ia') or ''
            resultados = res.get('resultados') or []
            renglones_nuevos = res.get('renglones_nuevos') or []
            modelo_usado = res.get('modelo_usado') or OCRIntegrationService._resolver_modelo_gemini()

            AuditService.registrar_evento(
                accion=AccionAuditoria.RECETA_ESCANEADA,
                usuario=request.user,
                resultado=ResultadoAuditoria.FALLO if error_ia else ResultadoAuditoria.EXITO,
                descripcion='Escaneo contextual con IA Gemini sobre orden médica saneada',
                metadata={
                    'modo': 'receta_contextual_ia',
                    'motor_ia': modelo_usado,
                    'renglones_contexto': len(contexto_renglones),
                    'renglones_actualizados': len(resultados),
                    'renglones_nuevos': len(renglones_nuevos),
                    'error_ia': error_ia,
                },
                request=request
            )

            return Response(
                {
                    "resultados": resultados,
                    "renglones_nuevos": renglones_nuevos,
                    "diagnostico_detectado": res.get('diagnostico_detectado') or '',
                    "notas_muestra": res.get('notas_muestra') or '',
                    "modelo_usado": modelo_usado,
                    "error_ia": error_ia,
                    "total_procesados": len(resultados) + len(renglones_nuevos),
                },
                status=status.HTTP_200_OK
            )

        recortes = data.get('recortes') or []
        resultados = OCRIntegrationService.interpretar_recortes_seleccionados(recortes)
        modelo_usado = OCRIntegrationService._resolver_modelo_gemini()

        AuditService.registrar_evento(
            accion=AccionAuditoria.RECETA_ESCANEADA,
            usuario=request.user,
            resultado=ResultadoAuditoria.EXITO,
            descripcion='Escaneo con IA Gemini sobre recortes seleccionados',
            metadata={
                'recortes_enviados': len(recortes),
                'recortes_resueltos': sum(1 for r in resultados if r.get('recomendados')),
                'modo': 'recortes_bajo_demanda_ia',
                'motor_ia': modelo_usado,
            },
            request=request
        )

        return Response(
            {
                "resultados": resultados,
                "renglones_nuevos": [],
                "diagnostico_detectado": "",
                "notas_muestra": "",
                "modelo_usado": modelo_usado,
                "error_ia": "",
                "total_procesados": len(resultados)
            },
            status=status.HTTP_200_OK
        )


class PatronesPerfilesView(APIView):
    """
    Lista los perfiles y combos de rutina aprendidos o configurados formalmente por supervisión.
    """
    permission_classes = [IsAuthenticated, IsAdmisionOrJefa]

    def get(self, request: Request) -> Response:
        patrones = PerfilEstudioPatron.objects.filter(activo=True)
        data = []
        for p in patrones:
            estudios_nombres = list(
                Estudios.objects.filter(id__in=p.estudios_ids, activo=True).values('id', 'nombre', 'codigo_practica')
            )
            data.append({
                'id': p.id,
                'nombre_perfil': p.nombre_perfil,
                'disparadores': p.disparadores,
                'estudios_ids': p.estudios_ids,
                'estudios': estudios_nombres,
                'frecuencia_uso': p.frecuencia_uso,
                'es_oficial': p.es_oficial
            })
        return Response(data, status=status.HTTP_200_OK)


def _obtener_configuracion_ocr() -> CalibracionComparadorVisual:
    """Obtiene o inicializa el singleton de configuración y calibración OCR."""
    singleton = CalibracionComparadorVisual.objects.order_by('id').first()
    if singleton is None:
        singleton, _ = CalibracionComparadorVisual.objects.get_or_create(id=1)
    return singleton


def _serializar_configuracion_ocr(cfg: CalibracionComparadorVisual) -> dict:
    return {
        "entrenamiento_habilitado": bool(cfg.entrenamiento_habilitado),
        "total_votos_positivos": int(cfg.total_votos_positivos or 0),
        "total_votos_negativos": int(cfg.total_votos_negativos or 0),
        "fecha_actualizacion": cfg.fecha_actualizacion.isoformat() if cfg.fecha_actualizacion else None,
    }


class ConfiguracionOcrView(APIView):
    """
    Consulta y controla si el modo Entrenamiento / Por Recortes OCR está habilitado para Admisión.
    - GET: Admisión, Box, Jefa o Admin.
    - PATCH/PUT: exclusivo Jefa o Admin.
    """
    parser_classes = [JSONParser]

    def get_permissions(self):
        if self.request.method in ('GET', 'HEAD', 'OPTIONS'):
            return [IsAuthenticated(), IsAdmisionOrJefa()]
        return [IsAuthenticated(), IsJefaRole()]

    def get(self, request: Request) -> Response:
        cfg = _obtener_configuracion_ocr()
        return Response(_serializar_configuracion_ocr(cfg), status=status.HTTP_200_OK)

    def patch(self, request: Request) -> Response:
        if 'entrenamiento_habilitado' not in request.data or not isinstance(request.data.get('entrenamiento_habilitado'), bool):
            return Response(
                {
                    "error": "DATOS_INVALIDOS",
                    "detail": "El campo booleano 'entrenamiento_habilitado' es obligatorio."
                },
                status=status.HTTP_400_BAD_REQUEST
            )

        habilitado = bool(request.data.get('entrenamiento_habilitado'))
        cfg = _obtener_configuracion_ocr()
        cfg.entrenamiento_habilitado = habilitado
        cfg.save(update_fields=['entrenamiento_habilitado', 'fecha_actualizacion'])

        estado_txt = 'habilitado' if habilitado else 'bloqueado'
        AuditService.registrar_evento(
            accion=AccionAuditoria.OCR_CORREGIDO,
            usuario=request.user,
            resultado=ResultadoAuditoria.EXITO,
            descripcion=f'Modo entrenamiento OCR {estado_txt} por Jefatura',
            entidad_tipo='CalibracionComparadorVisual',
            entidad_id=cfg.pk,
            metadata={
                'modo': 'configuracion_ocr',
                'entrenamiento_habilitado': habilitado,
            },
            request=request
        )

        def _emitir_ocr_config_updated():
            try:
                channel_layer = get_channel_layer()
                if channel_layer:
                    async_to_sync(channel_layer.group_send)(
                        'sgtp_monitor_operativo',
                        {
                            'type': 'broadcast_event',
                            'payload': {
                                'event': 'OCR_CONFIG_UPDATED',
                                'entrenamiento_habilitado': habilitado,
                            }
                        }
                    )
            except Exception:
                pass

        transaction.on_commit(_emitir_ocr_config_updated)

        return Response(_serializar_configuracion_ocr(cfg), status=status.HTTP_200_OK)

    def put(self, request: Request) -> Response:
        return self.patch(request)


app_name = 'ocr_endpoints'

urlpatterns = [
    path('escanear-receta/', EscanearRecetaOCRView.as_view(), name='escanear-receta'),
    path('interpretar-recortes/', InterpretarRecortesIAView.as_view(), name='ocr-interpretar-recortes'),
    path('retroalimentar/', RetroalimentarOCRView.as_view(), name='ocr-retroalimentar'),
    path('patrones/', PatronesPerfilesView.as_view(), name='ocr-patrones'),
    path('configuracion/', ConfiguracionOcrView.as_view(), name='ocr-configuracion'),
]

__all__ = [
    'EscanearRecetaOCRView',
    'InterpretarRecortesIAView',
    'RetroalimentarOCRView',
    'PatronesPerfilesView',
    'ConfiguracionOcrView',
    'urlpatterns',
]
