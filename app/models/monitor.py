"""
Modelos ORM para Monitores de Sala de Espera, Seguridad de Pantalla Box y Web Push.
"""
import uuid
from django.conf import settings
from django.contrib.auth.hashers import make_password
from django.db import IntegrityError, models, transaction


class FormatoNombreBox(models.TextChoices):
    NOMBRE_APELLIDO = 'nombre_apellido', 'Nombre y Apellido'
    NOMBRE_INICIAL = 'nombre_inicial', 'Nombre e Inicial'
    SOLO_NOMBRE = 'solo_nombre', 'Solo Nombre'


class ConfiguracionMonitores(models.Model):
    """
    Configuración singleton (pk=1) de los Monitores de Sala de Espera (Admisión y Box),
    voces TTS y seguridad por clave/bloqueo del Monitor de Box.
    """
    formato_nombre_box = models.CharField(
        max_length=25,
        choices=FormatoNombreBox.choices,
        default=FormatoNombreBox.NOMBRE_APELLIDO,
        verbose_name="Formato de Nombre en Monitor Box"
    )
    voz_admision = models.CharField(
        max_length=60,
        default='es-AR-ElenaNeural',
        verbose_name="Voz TTS Monitor de Admisión"
    )
    voz_box = models.CharField(
        max_length=60,
        default='es-AR-TomasNeural',
        verbose_name="Voz TTS Monitor de Box"
    )
    velocidad_voz = models.FloatField(
        default=1.0,
        verbose_name="Velocidad de Voz TTS (0.85 a 1.15)"
    )
    clave_box_hash = models.CharField(
        max_length=256,
        blank=True,
        default='',
        verbose_name="Hash de Clave del Monitor de Box"
    )
    token_version = models.PositiveIntegerField(
        default=1,
        verbose_name="Versión de Token del Monitor de Box"
    )
    clave_totem_hash = models.CharField(
        max_length=256,
        blank=True,
        default='',
        verbose_name="Hash de Clave del Tótem"
    )
    token_version_totem = models.PositiveIntegerField(
        default=1,
        verbose_name="Versión de Token del Tótem"
    )
    intentos_fallidos_box = models.PositiveSmallIntegerField(
        default=0,
        verbose_name="Intentos Fallidos Consecutivos en Monitor de Box"
    )
    monitor_box_bloqueado = models.BooleanField(
        default=False,
        verbose_name="Monitor de Box Bloqueado por Intentos Fallidos"
    )
    bloqueado_en = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name="Fecha y Hora de Bloqueo del Monitor Box"
    )
    ultima_ip_fallo = models.CharField(
        max_length=45,
        blank=True,
        default='',
        verbose_name="Última IP con Intento Fallido en Monitor Box"
    )
    actualizado_por = models.ForeignKey(
        'app.Personal',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='configuraciones_monitores',
        verbose_name="Última Modificación Por"
    )
    updated_at = models.DateTimeField(
        auto_now=True,
        verbose_name="Última Actualización"
    )

    class Meta:
        db_table = 'sgtp_configuracion_monitores'
        verbose_name = 'Configuración de Monitores'
        verbose_name_plural = 'Configuraciones de Monitores'

    def __str__(self) -> str:
        estado = 'Bloqueado' if self.monitor_box_bloqueado else 'Activo'
        return f"Configuración Monitores (v{self.token_version}, Box={estado})"

    @classmethod
    def get_solo(cls, for_update: bool = False) -> 'ConfiguracionMonitores':
        """
        Retorna la instancia singleton (pk=1), creándola si aún no existe.
        Si MONITOR_BOX_DEFAULT_PASSCODE está configurado al crear el singleton,
        lo almacena hasheado con make_password.
        """
        qs = cls.objects.select_for_update() if for_update else cls.objects
        obj = qs.filter(pk=1).first()
        if obj is not None:
            return obj

        default_passcode = str(getattr(settings, 'MONITOR_BOX_DEFAULT_PASSCODE', '') or '').strip()
        clave_hash = make_password(default_passcode) if default_passcode else ''
        try:
            with transaction.atomic():
                obj, _ = cls.objects.get_or_create(
                    pk=1,
                    defaults={'clave_box_hash': clave_hash},
                )
        except IntegrityError:
            obj = cls.objects.get(pk=1)

        if for_update:
            obj = cls.objects.select_for_update().get(pk=1)
        return obj


class SuscripcionPushTurno(models.Model):
    """
    Suscripción Web Push anónima asociada a un número de llamado diario (ZERO PHI).
    """
    id = models.UUIDField(
        primary_key=True,
        default=uuid.uuid4,
        editable=False,
        verbose_name="Identificador de Suscripción Push"
    )
    fecha = models.DateField(
        db_index=True,
        verbose_name="Fecha Local (ART) del Turno"
    )
    numero_llamado = models.CharField(
        max_length=20,
        db_index=True,
        verbose_name="Número de Llamado Normalizado"
    )
    endpoint = models.TextField(
        verbose_name="Endpoint Web Push"
    )
    p256dh = models.CharField(
        max_length=255,
        verbose_name="Clave Pública P256DH"
    )
    auth = models.CharField(
        max_length=255,
        verbose_name="Secreto de Autenticación Push"
    )
    activa = models.BooleanField(
        default=True,
        verbose_name="Suscripción Activa"
    )
    created_at = models.DateTimeField(
        auto_now_add=True,
        verbose_name="Fecha de Creación"
    )
    updated_at = models.DateTimeField(
        auto_now=True,
        verbose_name="Última Actualización"
    )

    class Meta:
        db_table = 'sgtp_suscripcion_push_turno'
        verbose_name = 'Suscripción Push de Turno'
        verbose_name_plural = 'Suscripciones Push de Turnos'
        constraints = [
            models.UniqueConstraint(
                fields=['fecha', 'endpoint', 'numero_llamado'],
                name='uq_push_fecha_endpoint_num'
            ),
        ]
        indexes = [
            models.Index(fields=['fecha', 'numero_llamado', 'activa'], name='idx_push_fec_num_act'),
        ]

    def __str__(self) -> str:
        return f"Push {self.numero_llamado} ({self.fecha}) [{'Activa' if self.activa else 'Inactiva'}]"


__all__ = [
    'FormatoNombreBox',
    'ConfiguracionMonitores',
    'SuscripcionPushTurno',
]
