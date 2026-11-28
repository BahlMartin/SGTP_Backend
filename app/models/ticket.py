"""
Modelos de Datos para Tickets Asistenciales, Clasificación de Triage y Estudios Asociados.
"""
import uuid
from django.db import models
from django.core.exceptions import ValidationError
from auditlog.registry import auditlog

from app.models.common import SoftDeleteModel
from app.models.user import Personal
from app.models.patient import Paciente
from app.models.studies import Estudios
from app.models.box import Box


class EstadoTicket(models.TextChoices):
    PENDIENTE = 'Pendiente', 'Pendiente en Sala de Espera'
    EN_ATENCION = 'En Atencion', 'En Atención en Box'
    FINALIZADO = 'Finalizado', 'Atención Finalizada'
    CANCELADO = 'Cancelado', 'Ticket Cancelado / Ausente'


class ClasificacionTriage(models.TextChoices):
    GUARDIA = 'guardia', 'Guardia / Urgencia Inmediata'
    MEDICOS = 'medicos', 'Médicos / Personal Sanitario'
    DISCAPACIDAD = 'discapacidad', 'Discapacidad / Movilidad Reducida'
    ONCOLOGIA = 'oncologia', 'Pacientes Oncológicos'
    EXTRACCION_CON_TURNO = 'extraccion con turno', 'Extracción con Turno Previo'
    EXTRACCION_SIN_TURNO = 'extraccion sin turno', 'Extracción Espontánea sin Turno'
    OTRO = 'otro', 'Otro Tipo de Atención'


class Ticket(SoftDeleteModel):
    """
    Ticket asistencial emitido en Admisión.
    Gobierna el algoritmo de priorización multibox y posee una ventana de inmutabilidad de 24h.
    """
    id_ticket = models.UUIDField(
        primary_key=True,
        default=uuid.uuid4,
        editable=False,
        verbose_name="Identificador Universal del Ticket"
    )
    num_totem = models.CharField(
        max_length=50,
        db_index=True,
        verbose_name="Número Manual Tótem / Externo"
    )
    fecha_hora_admision = models.DateTimeField(
        auto_now_add=True,
        db_index=True,
        verbose_name="Fecha y Hora de Admisión (UTC)"
    )
    personal_admision = models.ForeignKey(
        Personal,
        on_delete=models.PROTECT,
        related_name='tickets_admitidos',
        verbose_name="Operador de Admisión"
    )
    paciente = models.ForeignKey(
        Paciente,
        on_delete=models.PROTECT,
        related_name='tickets',
        verbose_name="Paciente Asociado"
    )
    clasificacion_triage = models.CharField(
        max_length=40,
        choices=ClasificacionTriage.choices,
        db_index=True,
        verbose_name="Clasificación de Triage Asistencial"
    )
    justificacion_otro = models.TextField(
        blank=True,
        null=True,
        verbose_name="Justificación médica (Obligatoria si triage='Otro')"
    )
    estado = models.CharField(
        max_length=30,
        choices=EstadoTicket.choices,
        default=EstadoTicket.PENDIENTE,
        db_index=True,
        verbose_name="Estado de Atención del Ticket"
    )
    box_actual = models.ForeignKey(
        Box,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='tickets_atendidos',
        verbose_name="Box que está atendiendo"
    )
    fecha_estimada_entrega = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name="Fecha Estimada de Entrega de Resultados"
    )
    intentos_llamado = models.PositiveSmallIntegerField(
        default=0,
        verbose_name="Cantidad de Llamados en Box"
    )
    ultimo_llamado_at = models.DateTimeField(
        null=True,
        blank=True,
        db_index=True,
        verbose_name="Fecha y Hora del Último Llamado en Box"
    )

    class Meta:
        db_table = 'sgtp_ticket'
        verbose_name = 'Ticket de Atención'
        verbose_name_plural = 'Tickets de Atención'
        ordering = ['fecha_hora_admision']
        indexes = [
            models.Index(fields=['estado', 'clasificacion_triage', 'fecha_hora_admision']),
        ]

    def clean(self) -> None:
        super().clean()
        if self.clasificacion_triage == ClasificacionTriage.OTRO and not (self.justificacion_otro and self.justificacion_otro.strip()):
            raise ValidationError({
                'justificacion_otro': "La justificación médica es estrictamente obligatoria cuando la clasificación de triage es 'Otro'."
            })

    @property
    def id(self):
        """Compatibilidad para accesos que asumen id en lugar de id_ticket."""
        return self.id_ticket

    def __str__(self) -> str:
        return f"Ticket {self.num_totem} ({self.clasificacion_triage}) - [{self.estado}]"


class OrigenEstudio(models.TextChoices):
    ADMISION = 'admision', 'Ingresado en Admisión'
    BOX = 'box', 'Agregado en Box de Extracción'


class EstadoEstudio(models.TextChoices):
    SOLICITADO = 'Solicitado', 'Solicitado / Pendiente de Toma'
    REALIZADO = 'Realizado', 'Muestra Tomada'
    CANCELADO = 'Cancelado', 'Cancelado / No Requerido'


class TicketEstudios(models.Model):
    """
    Relación N:M entre un Ticket y los Estudios solicitados en dicha orden asistencial.
    """
    id = models.AutoField(primary_key=True)
    ticket = models.ForeignKey(
        Ticket,
        on_delete=models.CASCADE,
        related_name='estudios',
        verbose_name="Ticket Asociado"
    )
    estudio = models.ForeignKey(
        Estudios,
        on_delete=models.PROTECT,
        related_name='tickets_asociados',
        verbose_name="Estudio / Práctica Médica"
    )
    estado = models.CharField(
        max_length=50,
        choices=EstadoEstudio.choices,
        default=EstadoEstudio.SOLICITADO,
        verbose_name="Estado de la Práctica"
    )
    origen = models.CharField(
        max_length=20,
        choices=OrigenEstudio.choices,
        default=OrigenEstudio.ADMISION,
        verbose_name="Origen de Carga del Estudio"
    )
    asignacion_box = models.ForeignKey(
        'app.AsignacionesBox',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='estudios_modificados',
        verbose_name="Atención en Box que modificó o agregó la práctica"
    )
    motivo_modificacion = models.CharField(
        max_length=255,
        blank=True,
        default='',
        null=True,
        verbose_name="Motivo de Modificación / Cancelación en Box"
    )
    modificado_por = models.ForeignKey(
        Personal,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='estudios_ticket_modificados',
        verbose_name="Personal que realizó la modificación"
    )
    fecha_hora_modificacion = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name="Fecha y Hora de la Modificación (UTC)"
    )
    observaciones = models.CharField(
        max_length=255,
        blank=True,
        default='',
        verbose_name="Observaciones Específicas"
    )
    etiqueta_impresa = models.BooleanField(
        default=False,
        verbose_name="Etiqueta Impresa"
    )
    etiqueta_impresa_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name="Fecha y Hora de Impresión de Etiqueta (UTC)"
    )
    etiqueta_impresa_por = models.ForeignKey(
        Personal,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='etiquetas_estudios_impresas',
        verbose_name="Personal que imprimió la etiqueta"
    )

    class Meta:
        db_table = 'sgtp_ticket_estudios'
        verbose_name = 'Estudio de Ticket'
        verbose_name_plural = 'Estudios de Tickets'
        unique_together = ('ticket', 'estudio')

    def __str__(self) -> str:
        return f"Ticket {self.ticket.num_totem} -> {self.estudio.nombre} ({self.estado})"


class NotificacionAdmision(models.Model):
    """
    Notificación persistida Box -> Admisión ante modificaciones de estudios en atención.
    Permite sincronización multi-puesto en tiempo real y trazabilidad de lectura.
    """
    id = models.AutoField(primary_key=True)
    ticket = models.ForeignKey(
        Ticket,
        on_delete=models.CASCADE,
        related_name='notificaciones_admision',
        verbose_name="Ticket Asociado"
    )
    tipo = models.CharField(
        max_length=40,
        default='ESTUDIOS_MODIFICADOS',
        verbose_name="Tipo de Notificación"
    )
    box_numero = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        verbose_name="Número de Box"
    )
    actor = models.ForeignKey(
        Personal,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='notificaciones_generadas',
        verbose_name="Personal que generó la notificación"
    )
    cambios = models.JSONField(
        default=list,
        verbose_name="Detalle de cambios de estudios"
    )
    leida = models.BooleanField(
        default=False,
        db_index=True,
        verbose_name="Notificación Leída"
    )
    leida_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name="Fecha y Hora de Lectura (UTC)"
    )
    leida_por = models.ForeignKey(
        Personal,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='notificaciones_leidas',
        verbose_name="Personal que marcó como leída"
    )
    created_at = models.DateTimeField(
        auto_now_add=True,
        db_index=True,
        verbose_name="Fecha y Hora de Creación (UTC)"
    )

    class Meta:
        db_table = 'sgtp_notificacion_admision'
        verbose_name = 'Notificación de Admisión'
        verbose_name_plural = 'Notificaciones de Admisión'
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['leida', '-created_at']),
        ]

    def __str__(self) -> str:
        return f"Notif {self.tipo} Ticket {self.ticket.num_totem} (leida={self.leida})"


# Registro de auditoría
auditlog.register(Ticket)
auditlog.register(TicketEstudios)
auditlog.register(NotificacionAdmision)


class ConfiguracionSlaTriage(models.Model):
    """
    Configuración de tiempos máximos objetivos (SLA) de espera por categoría de Triage.
    Permite a la jefatura calibrar los umbrales utilizados en los reportes operativos y gerenciales.
    """
    DEFAULT_CONFIGS = [
        ('guardia', 5, 'Urgencia Inmediata / Guardia Médica', 1),
        ('medicos', 10, 'Personal Sanitario y Médicos del Hospital', 2),
        ('discapacidad', 10, 'Movilidad Reducida y Adultos Mayores', 3),
        ('oncologia', 15, 'Pacientes Oncológicos e Inmunodeprimidos', 4),
        ('extraccion con turno', 15, 'Extracción con Turno Programado', 5),
        ('extraccion sin turno', 30, 'Extracción Espontánea sin Turno', 6),
        ('otro', 30, 'Atención Especial con Justificación Médica', 7),
    ]

    id = models.AutoField(primary_key=True)
    clasificacion_triage = models.CharField(
        max_length=50,
        choices=ClasificacionTriage.choices,
        unique=True,
        verbose_name="Clasificación de Triage"
    )
    tiempo_objetivo_minutos = models.PositiveIntegerField(
        default=15,
        verbose_name="Tiempo Objetivo de Espera (minutos)"
    )
    descripcion_prioridad = models.CharField(
        max_length=150,
        blank=True,
        default="",
        verbose_name="Descripción de la Prioridad Clínica"
    )
    orden = models.PositiveSmallIntegerField(
        default=1,
        verbose_name="Orden de Visualización"
    )
    updated_at = models.DateTimeField(
        auto_now=True,
        verbose_name="Última Modificación"
    )

    class Meta:
        db_table = 'sgtp_configuracion_sla_triage'
        verbose_name = 'Configuración de SLA de Triage'
        verbose_name_plural = 'Configuraciones de SLA de Triage'
        ordering = ['orden', 'id']

    def __str__(self) -> str:
        return f"SLA {self.clasificacion_triage}: {self.tiempo_objetivo_minutos} min"

    @classmethod
    def get_or_seed_defaults(cls):
        """Asegura que existan las configuraciones por defecto y las retorna."""
        for key, mins, desc, ord_num in cls.DEFAULT_CONFIGS:
            cls.objects.get_or_create(
                clasificacion_triage=key,
                defaults={
                    'tiempo_objetivo_minutos': mins,
                    'descripcion_prioridad': desc,
                    'orden': ord_num
                }
            )
        return cls.objects.all().order_by('orden')

    @classmethod
    def get_objetivos_map(cls) -> dict[str, float]:
        """Retorna un diccionario {clasificacion_triage: float(tiempo_objetivo_minutos)}."""
        try:
            cls.get_or_seed_defaults()
            return {
                obj.clasificacion_triage: float(obj.tiempo_objetivo_minutos)
                for obj in cls.objects.all()
            }
        except Exception:
            return {
                k: float(m) for k, m, _, _ in cls.DEFAULT_CONFIGS
            }


auditlog.register(ConfiguracionSlaTriage)

__all__ = [
    'EstadoTicket',
    'ClasificacionTriage',
    'OrigenEstudio',
    'EstadoEstudio',
    'Ticket',
    'TicketEstudios',
    'NotificacionAdmision',
    'ConfiguracionSlaTriage',
]
