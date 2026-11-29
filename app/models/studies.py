"""
Catálogo Maestro de Estudios Médicos y Prácticas de Laboratorio (Items).
Incluye modelos para Memoria Adaptativa, Reconocimiento de Patrones Clínicos y Co-ocurrencia.
"""
import hashlib
from django.conf import settings
from django.db import models
from auditlog.registry import auditlog

from app.core.fields import FernetEncryptedTextField


class TipoMuestra(models.TextChoices):
    EDTA = 'edta', 'EDTA'
    CITRATO = 'citrato', 'Citrato'
    ORINA = 'orina', 'Orina'
    MATERIA_FECAL = 'materia fecal', 'Materia Fecal'
    JERINGA = 'jeringa', 'Jeringa'
    SUERO = 'suero', 'Suero'
    OTRO = 'otro', 'Otro'


# Retrocompatibilidad de atributos
TipoMuestra.SANGRE = TipoMuestra.EDTA


class Seccion(models.TextChoices):
    BACTEREOLOGIA = 'Bactereologia', 'Bactereología'
    QUIMICA = 'quimica', 'Química'
    IAC = 'IAC', 'IAC'
    ENDOCRINOLOGIA = 'Endocrinologia', 'Endocrinología'
    MARCADORES_ONCOLOGICOS = 'Marcadores oncologicos', 'Marcadores Oncológicos'
    SEROLOGIA = 'serologia', 'Serología'
    VARIOS = 'varios', 'Varios'
    ORINA = 'orina', 'Orina'
    HEMATOLOGIA = 'hematologia', 'Hematología'
    PARASITOLOGIA = 'parasitologia', 'Parasitología'
    DETERMINACIONES_ESPECIALES = 'determinaciones especiales', 'Determinaciones Especiales'
    TOXICOLOGIA = 'toxicologia', 'Toxicología'


# Alias para la sección
SeccionEstudio = Seccion


class Estudios(models.Model):
    """
    Catálogo de prácticas y estudios clínicos bioquímicos.
    Utilizado por el módulo OCR para Fuzzy Matching y asignación en Tickets.
    """
    id = models.AutoField(primary_key=True)
    codigo_practica = models.CharField(
        max_length=50,
        unique=True,
        verbose_name="Código Único de Práctica"
    )
    nombre = models.CharField(
        max_length=255,
        db_index=True,
        verbose_name="Nombre  del Estudio"
    )
    seccion = models.CharField(
        max_length=50,
        choices=Seccion.choices,
        default=Seccion.VARIOS,
        verbose_name="Sección del Estudio"
    )
    tipo_muestra = models.CharField(
        max_length=50,
        choices=TipoMuestra.choices,
        default=TipoMuestra.OTRO,
        verbose_name="Tipo de Muestra Requerida"
    )
    activo = models.BooleanField(
        default=True,
        verbose_name="Práctica Habilitada / Activa"
    )
    demora_horas = models.PositiveIntegerField(
        default=24,
        verbose_name="Tiempo Estimado de Procesamiento (Horas)"
    )

    class Meta:
        db_table = 'sgtp_estudios'
        verbose_name = 'Estudio Médico'
        verbose_name_plural = 'Catálogo de Estudios Médicos'
        ordering = ['nombre']

    def __str__(self) -> str:
        return f"[{self.codigo_practica}] {self.nombre} ({self.tipo_muestra})"


class EstudioAliasAprendido(models.Model):
    """
    Memoria Adaptativa Individual: Registra equivalencias entre textos manuscritos/abreviaturas
    detectados por el OCR y estudios clínicos específicos validados por el personal.
    """
    id = models.AutoField(primary_key=True)
    texto_patron = models.CharField(
        max_length=255,
        db_index=True,
        verbose_name="Texto o Frase Normalizada"
    )
    estudio = models.ForeignKey(
        Estudios,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='alias_aprendidos',
        verbose_name="Estudio Oficial Asociado"
    )
    veces_confirmado = models.PositiveIntegerField(
        default=1,
        verbose_name="Veces Confirmado por Personal"
    )
    confianza_score = models.FloatField(
        default=100.0,
        verbose_name="Puntaje de Confianza"
    )
    estado_revision = models.CharField(
        max_length=30,
        choices=[
            ('APROBADO_AUTOMATICO', 'Aprobado Automático'),
            ('APROBADO', 'Aprobado por Admin'),
            ('REVISADO_JEFA', 'Revisado por Jefa'),
            ('PENDIENTE', 'Pendiente de Revisión'),
            ('RECHAZADO', 'Rechazado'),
            ('DESCARTADO', 'Descartado / Inactivo')
        ],
        default='APROBADO_AUTOMATICO',
        verbose_name="Estado de Moderación"
    )
    creado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='alias_ocr_creados',
        verbose_name="Personal Creador"
    )
    imagen_muestra = FernetEncryptedTextField(
        blank=True,
        null=True,
        default='',
        verbose_name="Recorte de Imagen del Renglón (Base64 WebP Cifrado)"
    )
    fecha_primer_registro = models.DateTimeField(auto_now_add=True)
    fecha_ultima_confirmacion = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'sgtp_estudios_alias_aprendidos'
        verbose_name = 'Alias de Estudio Aprendido'
        verbose_name_plural = 'Memoria de Alias Aprendidos'
        unique_together = ('texto_patron', 'estudio')
        ordering = ['-veces_confirmado', 'texto_patron']

    def __str__(self) -> str:
        estudio_nombre = self.estudio.nombre if self.estudio else 'DESCARTADO'
        return f"'{self.texto_patron}' -> {estudio_nombre} (x{self.veces_confirmado})"


class ConfirmacionAlias(models.Model):
    """
    Registro de confirmaciones por usuario distinto sobre un EstudioAliasAprendido.
    Evita que un único operador infle votos repetidos sobre el mismo alias.
    """
    id = models.AutoField(primary_key=True)
    alias = models.ForeignKey(
        EstudioAliasAprendido,
        on_delete=models.CASCADE,
        related_name='confirmaciones',
        verbose_name="Alias Aprendido"
    )
    usuario = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='confirmaciones_alias_ocr',
        verbose_name="Usuario Confirmante"
    )
    fecha_confirmacion = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'sgtp_estudios_confirmacion_alias'
        verbose_name = 'Confirmación de Alias OCR'
        verbose_name_plural = 'Confirmaciones de Alias OCR'
        constraints = [
            models.UniqueConstraint(
                fields=['alias', 'usuario'],
                name='uq_confirmacion_alias_usuario',
            )
        ]

    def __str__(self) -> str:
        return f"Confirmación Alias #{self.alias_id} por Usuario #{self.usuario_id}"


class PerfilEstudioPatron(models.Model):
    """
    Combos y Baterías de Rutina: Agrupa estudios solicitados habitualmente bajo frases genéricas
    (ej: 'Rutina', 'Pre-quirúrgico'). Almacena directamente los IDs numéricos de cada estudio
    para lograr máxima velocidad sin sobrecarga de JOINs en PostgreSQL.
    """
    id = models.AutoField(primary_key=True)
    nombre_perfil = models.CharField(
        max_length=150,
        unique=True,
        verbose_name="Nombre del Perfil o Combo"
    )
    disparadores = models.JSONField(
        default=list,
        help_text="Lista de frases o palabras clave que activan este combo (ej: ['rutina', 'lab general'])"
    )
    estudios_ids = models.JSONField(
        default=list,
        help_text="Lista de IDs numéricos de los estudios que componen este combo (ej: [1, 2, 5, 8])"
    )
    frecuencia_uso = models.PositiveIntegerField(
        default=1,
        verbose_name="Frecuencia de Uso"
    )
    activo = models.BooleanField(
        default=True,
        verbose_name="Perfil Habilitado"
    )
    es_oficial = models.BooleanField(
        default=False,
        verbose_name="Definido por Supervisión / Jefa"
    )
    estado_revision = models.CharField(
        max_length=20,
        choices=[
            ('APROBADO', 'Aprobado'),
            ('PENDIENTE', 'Pendiente de Revisión'),
            ('RECHAZADO', 'Rechazado'),
        ],
        default='PENDIENTE',
        db_index=True,
        verbose_name="Estado de Moderación"
    )
    creado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='patrones_ocr_creados',
        verbose_name="Personal Creador"
    )
    imagen_muestra = FernetEncryptedTextField(
        blank=True,
        null=True,
        default='',
        verbose_name="Recorte de Imagen del Renglón (Base64 WebP Cifrado)"
    )
    fecha_creacion = models.DateTimeField(auto_now_add=True)
    fecha_actualizacion = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'sgtp_perfiles_estudios_patron'
        verbose_name = 'Perfil / Combo de Estudios'
        verbose_name_plural = 'Perfiles y Combos de Rutina'
        ordering = ['-frecuencia_uso', 'nombre_perfil']

    def __str__(self) -> str:
        return f"{self.nombre_perfil} ({len(self.estudios_ids)} estudios) - Uso: {self.frecuencia_uso}"


class CoocurrenciaEstudio(models.Model):
    """
    Matriz Estadística de Afinidad: Registra qué estudios se solicitan juntos frecuentemente
    para permitir desambiguación contextual de renglones borrosos (Contextual Boosting).
    """
    id = models.AutoField(primary_key=True)
    estudio_a_id = models.IntegerField(db_index=True)
    estudio_b_id = models.IntegerField(db_index=True)
    veces_juntos = models.PositiveIntegerField(default=1)
    indice_afinidad = models.FloatField(default=0.0)
    estado_revision = models.CharField(
        max_length=20,
        choices=[
            ('APROBADO', 'Aprobado'),
            ('PENDIENTE', 'Pendiente de Revisión'),
            ('RECHAZADO', 'Rechazado'),
        ],
        default='PENDIENTE',
        db_index=True,
        verbose_name="Estado de Moderación"
    )
    creado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='coocurrencias_ocr_creadas',
        verbose_name="Personal Creador"
    )
    fecha_actualizacion = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'sgtp_estudios_coocurrencia'
        verbose_name = 'Coocurrencia de Estudios'
        verbose_name_plural = 'Matriz de Coocurrencias'
        unique_together = ('estudio_a_id', 'estudio_b_id')
        ordering = ['-veces_juntos']

    def __str__(self) -> str:
        return f"Estudio {self.estudio_a_id} + {self.estudio_b_id}: {self.veces_juntos} veces"


class RecorteImagenEstudio(models.Model):
    """
    Galería Histórica de Recortes Manuscritos (3FN): Almacena una sola vez cada recorte visual
    confirmado junto con su huella morfológica de trazado (22-hex).
    """
    id = models.AutoField(primary_key=True)
    estudios = models.ManyToManyField(
        Estudios,
        through='RecorteEstudio',
        related_name='recortes_visuales',
        verbose_name="Estudios Asociados al Recorte"
    )
    firma_visual = models.CharField(
        max_length=32,
        db_index=True,
        blank=True,
        default='',
        verbose_name="Huella de Trazado Perceptual (22-hex)"
    )
    texto_detectado = models.CharField(
        max_length=255,
        blank=True,
        default='',
        verbose_name="Texto Leído en el Recorte"
    )
    imagen_muestra = FernetEncryptedTextField(
        verbose_name="Recorte de Imagen del Renglón (Base64 WebP Cifrado)"
    )
    imagen_sha256 = models.CharField(
        max_length=64,
        db_index=True,
        blank=True,
        default='',
        verbose_name="SHA-256 del DataURL saneado"
    )
    estado_revision = models.CharField(
        max_length=20,
        choices=[
            ('APROBADO', 'Aprobado'),
            ('PENDIENTE', 'Pendiente de Revisión'),
            ('RECHAZADO', 'Rechazado'),
        ],
        default='PENDIENTE',
        db_index=True,
        verbose_name="Estado de Moderación"
    )
    creado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='recortes_ocr_creados',
        verbose_name="Personal Creador"
    )
    es_descarte = models.BooleanField(
        default=False,
        db_index=True,
        verbose_name="Marcado como Ruido / No Estudio"
    )
    votos_positivos = models.PositiveIntegerField(
        default=0,
        verbose_name="Votos Positivos (Bien)"
    )
    votos_negativos = models.PositiveIntegerField(
        default=0,
        verbose_name="Votos Negativos (Mal)"
    )
    fecha_registro = models.DateTimeField(auto_now_add=True, db_index=True)

    def save(self, *args, **kwargs):
        if self.imagen_muestra and not self.imagen_sha256:
            cleaned = str(self.imagen_muestra).strip()
            if cleaned and not cleaned.startswith('gAAAAA'):
                self.imagen_sha256 = hashlib.sha256(cleaned.encode('utf-8')).hexdigest()
        super().save(*args, **kwargs)

    class Meta:
        db_table = 'sgtp_recortes_imagen'
        verbose_name = 'Recorte Visual de Estudio'
        verbose_name_plural = 'Galería de Recortes Visuales'
        ordering = ['-fecha_registro']

    def __str__(self) -> str:
        return f"Recorte #{self.id} ({self.firma_visual[:12] or 'sin-hash'}) - '{self.texto_detectado[:30]}'"


class RecorteEstudio(models.Model):
    """
    Tabla intermedia explícita (N:M normalizada en 3FN) que vincula cada recorte visual
    con los 1, 2, 3 o más estudios seleccionados sin duplicar la imagen en Base64.
    """
    id = models.AutoField(primary_key=True)
    recorte = models.ForeignKey(
        RecorteImagenEstudio,
        on_delete=models.CASCADE,
        related_name='asociaciones_estudios',
        verbose_name="Recorte Visual"
    )
    estudio = models.ForeignKey(
        Estudios,
        on_delete=models.CASCADE,
        related_name='asociaciones_recortes',
        verbose_name="Estudio Asociado"
    )
    fecha_asociacion = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'sgtp_estudios_recortes'
        verbose_name = 'Asociación Recorte - Estudio'
        verbose_name_plural = 'Asociaciones Recorte - Estudio'
        unique_together = ('recorte', 'estudio')
        ordering = ['id']

    def __str__(self) -> str:
        return f"Recorte #{self.recorte_id} -> {self.estudio.nombre}"


class FeedbackComparacionTrazo(models.Model):
    """
    Registro de evaluaciones humanas (Bien / Mal) sobre coincidencias de trazos históricos,
    conservando la imagen/firma de consulta y las métricas OpenCV de esa comparación.
    """
    id = models.AutoField(primary_key=True)
    recorte_historico = models.ForeignKey(
        RecorteImagenEstudio,
        on_delete=models.CASCADE,
        related_name='evaluaciones_trazo',
        verbose_name="Recorte Histórico Evaluado"
    )
    es_correcto = models.BooleanField(
        db_index=True,
        verbose_name="Evaluación Positiva (Bien)"
    )
    firma_visual_consulta = models.CharField(
        max_length=32,
        blank=True,
        default='',
        db_index=True,
        verbose_name="Huella Visual de Consulta"
    )
    texto_consulta = models.CharField(
        max_length=255,
        blank=True,
        default='',
        verbose_name="Texto OCR de Consulta"
    )
    imagen_consulta = FernetEncryptedTextField(
        blank=True,
        default='',
        verbose_name="Recorte de Imagen de Consulta (Base64 WebP Cifrado)"
    )
    creado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='feedbacks_trazo_creados',
        verbose_name="Personal Evaluador"
    )
    estudios_confirmados_ids = models.JSONField(
        default=list,
        verbose_name="IDs de Estudios Confirmados"
    )
    score_base = models.FloatField(null=True, blank=True)
    hog_cos = models.FloatField(null=True, blank=True)
    chamfer_sim = models.FloatField(null=True, blank=True)
    min_zone_chamfer = models.FloatField(null=True, blank=True)
    ncc_sim = models.FloatField(null=True, blank=True)
    ar_diff = models.FloatField(null=True, blank=True)
    fecha_registro = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        db_table = 'sgtp_feedback_comparacion_trazo'
        verbose_name = 'Feedback de Comparación de Trazo'
        verbose_name_plural = 'Feedbacks de Comparación de Trazos'
        ordering = ['-fecha_registro']

    def __str__(self) -> str:
        etiqueta = 'Bien' if self.es_correcto else 'Mal'
        return f"Feedback #{self.id} ({etiqueta}) -> Recorte #{self.recorte_historico_id}"


class CalibracionComparadorVisual(models.Model):
    """
    Singleton de pesos calibrados del comparador visual OpenCV aprendidos
    de forma acotada a partir del feedback humano acumulado.
    """
    id = models.AutoField(primary_key=True)
    peso_hog = models.FloatField(default=0.25)
    peso_chamfer = models.FloatField(default=0.40)
    peso_zonas = models.FloatField(default=0.15)
    peso_ncc = models.FloatField(default=0.20)
    total_votos_positivos = models.PositiveIntegerField(default=0)
    total_votos_negativos = models.PositiveIntegerField(default=0)
    entrenamiento_habilitado = models.BooleanField(
        default=False,
        verbose_name="Modo Entrenamiento OCR Habilitado",
    )
    fecha_actualizacion = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'sgtp_calibracion_comparador_visual'
        verbose_name = 'Calibración del Comparador Visual'
        verbose_name_plural = 'Calibración del Comparador Visual'

    def __str__(self) -> str:
        return (
            f"Calibración Visual (HOG={self.peso_hog:.2f}, Chamfer={self.peso_chamfer:.2f}, "
            f"Zonas={self.peso_zonas:.2f}, NCC={self.peso_ncc:.2f})"
        )


# Alias arquitectónico estándar Item
Item = Estudios
CatalogItem = Estudios

# Registro de auditoría (excluyendo imágenes Base64 en los 4 modelos OCR)
auditlog.register(Estudios)
auditlog.register(EstudioAliasAprendido, exclude_fields=['imagen_muestra'])
auditlog.register(ConfirmacionAlias)
auditlog.register(PerfilEstudioPatron, exclude_fields=['imagen_muestra'])
auditlog.register(RecorteImagenEstudio, exclude_fields=['imagen_muestra'])
auditlog.register(RecorteEstudio)
auditlog.register(FeedbackComparacionTrazo, exclude_fields=['imagen_consulta'])
auditlog.register(CalibracionComparadorVisual)

__all__ = [
    'TipoMuestra',
    'Seccion',
    'SeccionEstudio',
    'Estudios',
    'EstudioAliasAprendido',
    'ConfirmacionAlias',
    'PerfilEstudioPatron',
    'CoocurrenciaEstudio',
    'RecorteImagenEstudio',
    'RecorteEstudio',
    'FeedbackComparacionTrazo',
    'CalibracionComparadorVisual',
    'Item',
    'CatalogItem',
]
