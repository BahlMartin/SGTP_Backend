"""
Modelo de Pacientes con Cifrado a Nivel de Campo (Field-Level Encryption - FLE).
Garantiza confidencialidad de datos médicos (PHI) en la base de datos.
"""
import hashlib
import hmac
import re
from django.conf import settings
from django.db import models
from django.core.exceptions import ValidationError
from auditlog.registry import auditlog

from app.models.common import SoftDeleteModel
from app.core.fields import FernetEncryptedCharField
from app.core.validators import validar_solo_letras_min2, validar_dni_positivo, validar_texto


def normalizar_afiliado_para_hmac(valor) -> str:
    """Normaliza el número de afiliado al formato canónico en minúsculas para índice ciego HMAC."""
    if valor is None:
        return ''
    limpio = re.sub(r'\s*-\s*', '-', str(valor).strip())
    if not limpio:
        return ''
    if '-' in limpio:
        match_sufijo_corto = re.match(r'^(.+)-(\d)$', limpio)
        if match_sufijo_corto:
            limpio = f"{match_sufijo_corto.group(1)}-0{match_sufijo_corto.group(2)}"
        elif limpio.endswith('-'):
            base = limpio.rstrip('-').strip()
            limpio = f"{base}-00" if base else ''
    else:
        if re.fullmatch(r'\d{9,}', limpio) and limpio.endswith('00'):
            limpio = f"{limpio[:-2]}-00"
        else:
            limpio = f"{limpio}-00"
    return limpio.lower()


def calcular_hmac_afiliado(valor) -> str:
    """Calcula un HMAC-SHA256 determinístico (índice ciego) sobre el número de afiliado normalizado."""
    norm = normalizar_afiliado_para_hmac(valor)
    if not norm:
        return ''
    key = f"sgtp-afiliado-hmac:{settings.SECRET_KEY}".encode('utf-8')
    return hmac.new(key, norm.encode('utf-8'), hashlib.sha256).hexdigest()


class Paciente(SoftDeleteModel):
    """
    Representa a un paciente ingresado en el sistema hospitalario.
    Los campos identificatorios sensibles son cifrados en reposo mediante Fernet.
    """
    id_paciente = models.AutoField(primary_key=True)
    dni = models.IntegerField(
        unique=True,
        db_index=True,
        verbose_name="Documento Nacional de Identidad"
    )
    obra_social = models.CharField(
        max_length=150,
        verbose_name="Nombre de la Obra Social / Cobertura Médica"
    )
    num_obra_social = FernetEncryptedCharField(
        max_length=512,
        verbose_name="Número de Obra Social / Cobertura Médica (Cifrado FLE)"
    )
    num_obra_social_hmac = models.CharField(
        max_length=64,
        blank=True,
        default='',
        db_index=True,
        editable=False,
        verbose_name="Índice ciego HMAC de N° de Obra Social"
    )
    nombre = FernetEncryptedCharField(
        max_length=512,
        validators=[validar_solo_letras_min2],
        verbose_name="Nombre(s) (Cifrado FLE)"
    )
    apellidos = FernetEncryptedCharField(
        max_length=512,
        validators=[validar_solo_letras_min2],
        verbose_name="Apellido(s) (Cifrado FLE)"
    )
    fecha_creacion = models.DateTimeField(
        auto_now_add=True,
        verbose_name="Fecha de Alta en Sistema"
    )

    class Meta:
        db_table = 'sgtp_paciente'
        verbose_name = 'Paciente'
        verbose_name_plural = 'Pacientes'
        ordering = ['dni']

    def clean(self) -> None:
        super().clean()
        validar_dni_positivo(self.dni)
        validar_texto(self.obra_social, "El nombre de la obra social es obligatorio.")
        if self.obra_social:
            self.obra_social = self.obra_social.strip()
        if self.nombre:
            validar_solo_letras_min2(str(self.nombre))
        if self.apellidos:
            validar_solo_letras_min2(str(self.apellidos))

    def save(self, *args, **kwargs):
        self.num_obra_social_hmac = calcular_hmac_afiliado(self.num_obra_social)
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"Paciente #{self.pk} ({self.obra_social})"

    @property
    def apellido(self):
        """Alias de compatibilidad para referencias en singular."""
        return self.apellidos

    @apellido.setter
    def apellido(self, value):
        self.apellidos = value


# Registro de auditoría sin PHI en claro
auditlog.register(Paciente, exclude_fields=['nombre', 'apellidos', 'num_obra_social', 'num_obra_social_hmac'])

__all__ = ['Paciente', 'calcular_hmac_afiliado', 'normalizar_afiliado_para_hmac']
