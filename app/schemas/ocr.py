"""
Serializadores DRF y Esquemas para Integración OCR, Memoria Adaptativa y Retroalimentación.
"""
from typing import List, Dict, Any
from rest_framework import serializers
from app.core.image_validation import ImageValidationError, validar_data_url

MAX_TEXTOS = 60
MAX_TEXTO_LEN = 300
MAX_RECORTES = 12
MAX_RECORTES_ESCANEO = 60
MAX_ESTUDIOS_CONFIRMACION = 40
MAX_CONTEXTO_RENGLONES = 60
MAX_RECORTE_DATAURL_LEN = 100_000
MAX_CONTEXTUAL_DATAURL_LEN = 8_000_000


def _validar_recorte_data_url_opcional(value: str, field_name: str = 'imagen') -> str:
    cleaned = str(value or '').strip()
    if not cleaned:
        return ''
    try:
        validar_data_url(
            cleaned,
            max_len=MAX_RECORTE_DATAURL_LEN,
            max_width=2000,
            max_height=1000,
            max_pixels=1_000_000,
        )
    except ImageValidationError as exc:
        raise serializers.ValidationError({field_name: str(exc)})
    return cleaned


class RecetaUploadSerializer(serializers.Serializer):
    file = serializers.FileField(
        required=False,
        help_text="Archivo de imagen de la receta médica (JPG, PNG)."
    )
    imagen = serializers.FileField(
        required=False,
        help_text="Alias alternativo de archivo de imagen de la receta médica."
    )
    textos = serializers.ListField(
        child=serializers.CharField(allow_blank=True, max_length=MAX_TEXTO_LEN),
        required=False,
        max_length=MAX_TEXTOS,
        help_text="Array de cadenas de texto extraídas por el OCR en cliente (Tesseract.js)."
    )
    firmas_visuales = serializers.ListField(
        child=serializers.CharField(allow_blank=True, max_length=64),
        required=False,
        default=list,
        max_length=MAX_TEXTOS,
        help_text="Huellas visuales perceptuales opcionales paralelas a cada renglón."
    )
    recortes_imagen = serializers.ListField(
        child=serializers.CharField(allow_blank=True, max_length=MAX_RECORTE_DATAURL_LEN),
        required=False,
        default=list,
        max_length=MAX_RECORTES_ESCANEO,
        help_text="Recortes visuales DataURL opcionales paralelos a cada renglón para lectura cursiva asistida."
    )
    usar_vision_ia = serializers.BooleanField(
        required=False,
        default=False,
        help_text="Si es True, habilita asistencia automática de Visión IA sobre bloques dudosos."
    )
    deduplicar_imagenes = serializers.BooleanField(
        required=False,
        default=False,
        help_text="Si es True, deduplica Base64 en `imagenes_recortes` por `recorte_id`."
    )

    def validate_recortes_imagen(self, value: List[str]) -> List[str]:
        validados: List[str] = []
        for idx, item in enumerate(value or []):
            cleaned = str(item or '').strip()
            if cleaned:
                try:
                    validar_data_url(
                        cleaned,
                        max_len=MAX_RECORTE_DATAURL_LEN,
                        max_width=2000,
                        max_height=1000,
                        max_pixels=1_000_000,
                    )
                except ImageValidationError as exc:
                    raise serializers.ValidationError(f"Recorte en índice {idx} inválido: {exc}")
            validados.append(cleaned)
        return validados

    def validate(self, attrs: Dict[str, Any]) -> Dict[str, Any]:
        has_textos = attrs.get('textos') is not None
        has_file = bool(attrs.get('file') or attrs.get('imagen'))
        if not has_textos and not has_file:
            raise serializers.ValidationError(
                "Debe enviar un array 'textos' o un archivo de imagen en 'file'/'imagen'."
            )
        return attrs


class OCRScanRequestSerializer(RecetaUploadSerializer):
    pass


class OCRResultadoEstudioSerializer(serializers.Serializer):
    id_estudio = serializers.IntegerField()
    codigo_practica = serializers.CharField()
    nombre = serializers.CharField()
    tipo_muestra = serializers.CharField()
    similitud_score = serializers.FloatField()
    texto_detectado_origen = serializers.CharField()
    origen_deteccion = serializers.CharField(required=False, allow_blank=True)
    preseleccionado = serializers.BooleanField(required=False, default=True)
    veces_confirmado = serializers.IntegerField(required=False, default=0)
    imagen_muestra = serializers.CharField(required=False, allow_blank=True, allow_null=True)


class OCRTrazoCoincidenteSerializer(serializers.Serializer):
    recorte_id = serializers.IntegerField()
    imagen_muestra = serializers.CharField(required=False, allow_blank=True, default='')
    estudios_ids = serializers.ListField(
        child=serializers.IntegerField(),
        required=False,
        default=list
    )
    estudios_nombres = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        default=list
    )
    similitud_score = serializers.FloatField()
    score_base = serializers.FloatField()
    metricas = serializers.DictField(required=False, default=dict)


class OCRRenglonMapeadoSerializer(serializers.Serializer):
    indice = serializers.IntegerField()
    texto_renglon = serializers.CharField()
    texto_normalizado = serializers.CharField()
    es_ruido_aprendido = serializers.BooleanField(default=False)
    combo_detectado = serializers.CharField(allow_null=True, required=False)
    imagen_muestra_conocida = serializers.CharField(allow_blank=True, allow_null=True, required=False)
    imagenes_muestra_conocidas = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        default=list
    )
    trazos_coincidentes = OCRTrazoCoincidenteSerializer(
        many=True,
        required=False,
        default=list
    )
    recomendados = OCRResultadoEstudioSerializer(many=True)


class OCRSugerenciaContextualSerializer(serializers.Serializer):
    id_estudio = serializers.IntegerField()
    nombre = serializers.CharField()
    codigo_practica = serializers.CharField()
    motivo = serializers.CharField()


class OCRScanResponseSerializer(serializers.Serializer):
    mensaje = serializers.CharField()
    total_sugerencias = serializers.IntegerField()
    combo_detectado = serializers.CharField(allow_null=True, required=False)
    sugerencias = OCRResultadoEstudioSerializer(many=True)
    renglones = OCRRenglonMapeadoSerializer(many=True, required=False)
    sugerencias_contextuales = OCRSugerenciaContextualSerializer(many=True, required=False)
    imagenes_recortes = serializers.DictField(
        child=serializers.CharField(allow_blank=True),
        required=False,
        default=dict
    )


class MetricasComparacionSerializer(serializers.Serializer):
    hog_cos = serializers.FloatField(required=False, allow_null=True)
    chamfer_sim = serializers.FloatField(required=False, allow_null=True)
    min_zone_chamfer = serializers.FloatField(required=False, allow_null=True)
    ncc_sim = serializers.FloatField(required=False, allow_null=True)
    ar_diff = serializers.FloatField(required=False, allow_null=True)


class AsociacionDirectaFeedbackSerializer(serializers.Serializer):
    texto = serializers.CharField(max_length=MAX_TEXTO_LEN)
    estudio_id = serializers.IntegerField(min_value=1)


class RecorteDescartadoFeedbackSerializer(serializers.Serializer):
    texto = serializers.CharField(required=False, allow_blank=True, default='', max_length=MAX_TEXTO_LEN)
    imagen_muestra = serializers.CharField(required=False, allow_blank=True, allow_null=True, default='', max_length=MAX_RECORTE_DATAURL_LEN)

    def validate_imagen_muestra(self, value: str) -> str:
        cleaned = str(value or '').strip()
        if not cleaned:
            return ''
        try:
            validar_data_url(cleaned, max_len=MAX_RECORTE_DATAURL_LEN, max_width=2000, max_height=1000, max_pixels=1_000_000)
        except ImageValidationError as exc:
            raise serializers.ValidationError(str(exc))
        return cleaned


class RenglonConfirmadoFeedbackSerializer(serializers.Serializer):
    texto = serializers.CharField(max_length=MAX_TEXTO_LEN)
    estudios_ids = serializers.ListField(
        child=serializers.IntegerField(min_value=1),
        allow_empty=False,
        max_length=MAX_ESTUDIOS_CONFIRMACION,
    )
    imagen_muestra = serializers.CharField(required=False, allow_blank=True, allow_null=True, max_length=MAX_RECORTE_DATAURL_LEN)

    def validate_imagen_muestra(self, value: str) -> str:
        cleaned = str(value or '').strip()
        if not cleaned:
            return ''
        try:
            validar_data_url(cleaned, max_len=MAX_RECORTE_DATAURL_LEN, max_width=2000, max_height=1000, max_pixels=1_000_000)
        except ImageValidationError as exc:
            raise serializers.ValidationError(str(exc))
        return cleaned


class EvaluacionTrazoFeedbackSerializer(serializers.Serializer):
    recorte_id = serializers.IntegerField(min_value=1)
    es_correcto = serializers.BooleanField()
    texto_consulta = serializers.CharField(required=False, allow_blank=True, default='', max_length=MAX_TEXTO_LEN)
    firma_visual_consulta = serializers.CharField(required=False, allow_blank=True, default='', max_length=64)
    imagen_consulta = serializers.CharField(required=False, allow_blank=True, allow_null=True, default='', max_length=MAX_RECORTE_DATAURL_LEN)
    estudios_confirmados_ids = serializers.ListField(
        child=serializers.IntegerField(min_value=1),
        required=False,
        default=list,
        max_length=MAX_ESTUDIOS_CONFIRMACION,
    )
    score_base = serializers.FloatField(required=False, allow_null=True)
    metricas = MetricasComparacionSerializer(required=False, default=dict)

    def validate_imagen_consulta(self, value: str) -> str:
        cleaned = str(value or '').strip()
        if not cleaned:
            return ''
        try:
            validar_data_url(cleaned, max_len=MAX_RECORTE_DATAURL_LEN, max_width=2000, max_height=1000, max_pixels=1_000_000)
        except ImageValidationError as exc:
            raise serializers.ValidationError(str(exc))
        return cleaned


class RetroalimentacionOCRSerializer(serializers.Serializer):
    lineas_origen = serializers.ListField(
        child=serializers.CharField(max_length=MAX_TEXTO_LEN),
        required=False,
        max_length=MAX_TEXTOS,
        help_text="Líneas de texto observadas en la orden médica"
    )
    estudios_confirmados_ids = serializers.ListField(
        child=serializers.IntegerField(min_value=1),
        required=False,
        default=list,
        max_length=MAX_ESTUDIOS_CONFIRMACION,
        help_text="Lista de IDs de estudios confirmados en el ticket asistencial"
    )
    asociaciones_directas = AsociacionDirectaFeedbackSerializer(
        many=True,
        required=False,
        help_text="Lista de pares { texto, estudio_id } para aprendizaje léxico directo"
    )
    renglones_confirmados = RenglonConfirmadoFeedbackSerializer(
        many=True,
        required=False,
        default=list,
        help_text="Renglones validados con sus estudios asignados e imagen recortada"
    )
    lineas_descartadas = serializers.ListField(
        child=serializers.CharField(max_length=MAX_TEXTO_LEN),
        required=False,
        default=list,
        max_length=MAX_TEXTOS,
        help_text="Renglones marcados por el personal como ruido / no estudio"
    )
    recortes_descartados = RecorteDescartadoFeedbackSerializer(
        many=True,
        required=False,
        default=list,
        help_text="Lista opcional de { texto, imagen_muestra } descartados como ruido visual"
    )
    evaluaciones_trazos = EvaluacionTrazoFeedbackSerializer(
        many=True,
        required=False,
        default=list,
        help_text="Evaluaciones explícitas (Bien / Mal) sobre trazos históricos coincidentes."
    )

    def validate_asociaciones_directas(self, value: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        if len(value or []) > MAX_TEXTOS:
            raise serializers.ValidationError(f"Máximo {MAX_TEXTOS} asociaciones directas por solicitud.")
        return value

    def validate_renglones_confirmados(self, value: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        if len(value or []) > MAX_RECORTES_ESCANEO:
            raise serializers.ValidationError(f"Máximo {MAX_RECORTES_ESCANEO} renglones confirmados por solicitud.")
        return value

    def validate_recortes_descartados(self, value: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        if len(value or []) > MAX_RECORTES_ESCANEO:
            raise serializers.ValidationError(f"Máximo {MAX_RECORTES_ESCANEO} recortes descartados por solicitud.")
        return value

    def validate_evaluaciones_trazos(self, value: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        if len(value or []) > MAX_RECORTES_ESCANEO:
            raise serializers.ValidationError(f"Máximo {MAX_RECORTES_ESCANEO} evaluaciones de trazos por solicitud.")
        return value


class RecorteConsultaIASerializer(serializers.Serializer):
    indice = serializers.IntegerField(min_value=0)
    texto_ocr = serializers.CharField(required=False, allow_blank=True, default='', max_length=MAX_TEXTO_LEN)
    firma_visual = serializers.CharField(required=False, allow_blank=True, default='', max_length=64)
    imagen_recorte = serializers.CharField(allow_blank=False, max_length=MAX_RECORTE_DATAURL_LEN)

    def validate_imagen_recorte(self, value: str) -> str:
        cleaned = str(value or '').strip()
        try:
            validar_data_url(cleaned, max_len=MAX_RECORTE_DATAURL_LEN, max_width=2000, max_height=1000, max_pixels=1_000_000)
        except ImageValidationError as exc:
            raise serializers.ValidationError(str(exc))
        return cleaned


class ContextoRenglonIASerializer(serializers.Serializer):
    indice = serializers.IntegerField(min_value=0)
    texto_ocr = serializers.CharField(required=False, allow_blank=True, default='', max_length=MAX_TEXTO_LEN)


class InterpretarRecortesRequestSerializer(serializers.Serializer):
    recortes = RecorteConsultaIASerializer(
        many=True,
        required=False,
        default=list,
        help_text="Recortes aislados opcionales para compatibilidad retroactiva."
    )
    imagen_contextual = serializers.CharField(
        required=False,
        allow_blank=True,
        default='',
        max_length=MAX_CONTEXTUAL_DATAURL_LEN,
        help_text="Imagen DataURL única de la receta recortada/tapada sin PHI para lectura contextual en Gemini."
    )
    contexto_renglones = ContextoRenglonIASerializer(
        many=True,
        required=False,
        default=list,
        help_text="Renglones previos detectados por PaddleOCR para vincular resultados existentes e identificar faltantes."
    )

    def validate_recortes(self, value: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        if len(value or []) > MAX_RECORTES:
            raise serializers.ValidationError(f"Máximo {MAX_RECORTES} recortes por solicitud.")
        return value

    def validate_contexto_renglones(self, value: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        if len(value or []) > MAX_CONTEXTO_RENGLONES:
            raise serializers.ValidationError(f"Máximo {MAX_CONTEXTO_RENGLONES} renglones de contexto por solicitud.")
        return value

    def validate(self, attrs: Dict[str, Any]) -> Dict[str, Any]:
        recortes = attrs.get('recortes') or []
        imagen_ctx = str(attrs.get('imagen_contextual') or '').strip()
        if not imagen_ctx and not recortes:
            raise serializers.ValidationError(
                "Debe proporcionar 'imagen_contextual' o al menos un elemento en 'recortes'."
            )
        if imagen_ctx:
            try:
                validar_data_url(
                    imagen_ctx,
                    max_len=MAX_CONTEXTUAL_DATAURL_LEN,
                    max_width=4096,
                    max_height=4096,
                    max_pixels=16_777_216,
                )
            except ImageValidationError as exc:
                raise serializers.ValidationError({'imagen_contextual': str(exc)})
            attrs['imagen_contextual'] = imagen_ctx
        return attrs


# Alias
OCRUploadSchema = RecetaUploadSerializer

__all__ = [
    'RecetaUploadSerializer',
    'OCRScanRequestSerializer',
    'OCRResultadoEstudioSerializer',
    'OCRTrazoCoincidenteSerializer',
    'OCRRenglonMapeadoSerializer',
    'OCRSugerenciaContextualSerializer',
    'OCRScanResponseSerializer',
    'RenglonConfirmadoFeedbackSerializer',
    'EvaluacionTrazoFeedbackSerializer',
    'RetroalimentacionOCRSerializer',
    'RecorteConsultaIASerializer',
    'ContextoRenglonIASerializer',
    'InterpretarRecortesRequestSerializer',
    'OCRUploadSchema',
]
