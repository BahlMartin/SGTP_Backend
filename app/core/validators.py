"""
Validadores reutilizables para modelos y esquemas del SGTP.
Centraliza las reglas de validación de campos y datos de negocio transversales.
"""
from datetime import datetime, date
import re
from typing import Any, Optional, Tuple
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from rest_framework.exceptions import ValidationError as DRFValidationError


def validar_solo_letras_min2(valor: Any) -> None:
    """
    Valida que el valor tenga un mínimo de 2 caracteres y solo contenga letras
    (incluyendo tildes, diéresis y 'ñ') y espacios.
    """
    if valor is None:
        return
    texto = str(valor).strip()
    if len(texto) < 2:
        raise ValidationError("Debe contener un mínimo de 2 caracteres.")
    if not re.match(r'^[a-zA-ZáéíóúÁÉÍÓÚñÑüÜ\s]+$', texto):
        raise ValidationError("Solo se admiten caracteres alfabéticos y espacios.")


def validar_dni_positivo(valor):
    # Verifica si el valor (que ahora es un string) contiene solo números
    if not str(valor).isdigit():
        raise ValidationError("El DNI debe contener únicamente números positivos.")


def validar_texto(valor: Any, mensaje: Optional[str] = None) -> None:
    """
    Valida que el valor no sea nulo ni consista únicamente en espacios en blanco.
    """
    if valor is None or not str(valor).strip():
        raise ValidationError(mensaje or "El texto no puede estar vacío.")


def validar_formato_fecha(valor: Optional[Any], formato: str = '%Y-%m-%d') -> Optional[date]:
    """
    Valida y parsea una fecha opcional.
    - Si el valor es None o vacío, retorna None.
    - Si ya es un objeto datetime.date (o datetime), retorna el objeto date.
    - Si es string, intenta parsearlo con el formato YYYY-MM-DD.
    - Si el formato es inválido, lanza rest_framework.exceptions.ValidationError
      con el código y estructura estándar {"error": "FECHA_INVALIDA", "detail": "..."}.
    """
    if valor is None or valor == "":
        return None
    if isinstance(valor, datetime):
        return valor.date()
    if isinstance(valor, date):
        return valor

    texto = str(valor).strip()
    if not texto:
        return None

    try:
        return datetime.strptime(texto, formato).date()
    except (ValueError, TypeError):
        raise DRFValidationError(
            {"error": "FECHA_INVALIDA", "detail": f"Formato de fecha inválido. Utilice {formato}."},
            code="FECHA_INVALIDA"
        )


MAX_RANGO_DIAS_REPORTE = 90


def validar_rango_fechas(
    fecha_raw: Optional[Any] = None,
    fecha_desde_raw: Optional[Any] = None,
    fecha_hasta_raw: Optional[Any] = None,
    max_dias: int = MAX_RANGO_DIAS_REPORTE,
) -> Tuple[Optional[date], Optional[date]]:
    """
    Valida y resuelve un rango de fechas [fecha_desde, fecha_hasta] o una fecha única.
    - Si se proveen `fecha_desde` y/o `fecha_hasta`, se validan y se asegura que `fecha_desde <= fecha_hasta`.
    - Limita la amplitud máxima a `max_dias` (90 días por defecto).
    - Si no se proveen, se utiliza `fecha` como día único (`(fecha, fecha)`).
    """
    fecha_unica = validar_formato_fecha(fecha_raw)
    fecha_desde = validar_formato_fecha(fecha_desde_raw)
    fecha_hasta = validar_formato_fecha(fecha_hasta_raw)

    if fecha_desde or fecha_hasta:
        inicio = fecha_desde or fecha_hasta
        fin = fecha_hasta or fecha_desde
        if inicio and fin and inicio > fin:
            raise DRFValidationError(
                {
                    "error": "RANGO_FECHAS_INVALIDO",
                    "detail": "La fecha 'Desde' no puede ser posterior a la fecha 'Hasta'."
                },
                code="RANGO_FECHAS_INVALIDO"
            )
        if inicio and fin and (fin - inicio).days > max_dias:
            raise DRFValidationError(
                {
                    "error": "RANGO_FECHAS_EXCEDIDO",
                    "detail": f"El rango máximo permitido es de {max_dias} días."
                },
                code="RANGO_FECHAS_EXCEDIDO"
            )
        return inicio, fin

    return fecha_unica, fecha_unica


def validar_formato_email(valor: Optional[Any]) -> str:
    """
    Valida que el correo electrónico no esté vacío y tenga un formato válido.
    Si no es válido, lanza rest_framework.exceptions.ValidationError con estructura estándar.
    """
    texto = str(valor or "").strip()
    if not texto:
        raise DRFValidationError(
            {
                "error": "EMAIL_INVALIDO",
                "detail": "Debe ingresar una dirección de correo electrónico válida.",
                "detalle": "Debe ingresar una dirección de correo electrónico válida."
            },
            code="EMAIL_INVALIDO"
        )
    try:
        validate_email(texto)
        return texto
    except ValidationError:
        raise DRFValidationError(
            {
                "error": "EMAIL_INVALIDO",
                "detail": f"El formato del correo electrónico '{texto}' no es válido.",
                "detalle": f"El formato del correo electrónico '{texto}' no es válido."
            },
            code="EMAIL_INVALIDO"
        )


__all__ = [
    'validar_solo_letras_min2',
    'validar_dni_positivo',
    'validar_texto',
    'validar_formato_fecha',
    'validar_rango_fechas',
    'validar_formato_email',
]
