"""
Servicio de Integridad y Gestión Asistencial de Pacientes.
Centraliza la lógica de negocio, búsqueda (DNI + N° de Afiliado FLE) y validación
bidireccional obligatoria entre DNI y Número de Afiliado (FLE).
"""
import re
from typing import Any, Dict, List, Optional
from django.db.models import CharField
from django.db.models.functions import Cast
from rest_framework.exceptions import ValidationError
from app.models.patient import Paciente


class PatientService:
    """
    Servicio de dominio para Pacientes.
    Garantiza la consistencia e integridad entre DNI y Número de Afiliado/Obra Social.
    """

    @classmethod
    def normalizar_num_afiliado(
        cls,
        valor: Optional[Any],
        required: bool = False,
        field_error_key: str = 'num_obra_social',
    ) -> str:
        """
        Limpia y normaliza el número de afiliado al formato compuesto `base-XX`.
        - Si contiene `-`: normaliza sufijo de 1 dígito a 2 dígitos (`34567-1` -> `34567-01`)
          y guiones finales sin sufijo a `-00` (`34567-` -> `34567-00`).
        - Si no contiene `-`: si tiene 9 o más dígitos y termina en `00`, inserta el guion
          antes de los últimos dos ceros (`4522710300` -> `45227103-00`); en caso contrario
          agrega `-00` (`148992322` -> `148992322-00`, `18434291` -> `18434291-00`).
        """
        if valor is None:
            limpio = ""
        else:
            limpio = re.sub(r'\s*-\s*', '-', str(valor).strip())

        if limpio:
            if '-' in limpio:
                match_sufijo_corto = re.match(r'^(.+)-(\d)$', limpio)
                if match_sufijo_corto:
                    limpio = f"{match_sufijo_corto.group(1)}-0{match_sufijo_corto.group(2)}"
                elif limpio.endswith('-'):
                    base = limpio.rstrip('-').strip()
                    limpio = f"{base}-00" if base else ""
            else:
                if re.fullmatch(r'\d{9,}', limpio) and limpio.endswith('00'):
                    limpio = f"{limpio[:-2]}-00"
                else:
                    limpio = f"{limpio}-00"

        if required and not limpio:
            raise ValidationError({
                field_error_key: "El número de afiliado es obligatorio."
            })

        return limpio

    @classmethod
    def validar_consistencia_afiliado_y_dni(
        cls,
        dni: int,
        num_obra_social: Optional[str] = None,
        exclude_paciente_id: Optional[int] = None,
        field_error_key: str = 'paciente_datos'
    ) -> None:
        """
        Valida bidireccionalmente la relación entre DNI y Número de Afiliado:
        0. El número de afiliado es siempre obligatorio (no existe paciente particular).
        1. Si el DNI ya existe, el número de afiliado no puede diferir del registrado.
        2. Si el número de afiliado está presente, no puede pertenecer a otro paciente activo con diferente DNI.
        """
        afiliado_ingresado = cls.normalizar_num_afiliado(num_obra_social)
        if not afiliado_ingresado:
            raise ValidationError({
                field_error_key: "El número de afiliado es obligatorio. No se admiten pacientes sin número de afiliado."
            })

        # 1. Verificar si el paciente con ese DNI ya existe
        paciente_query = Paciente.objects.filter(dni=dni, is_deleted=False)
        if exclude_paciente_id:
            paciente_query = paciente_query.exclude(id_paciente=exclude_paciente_id)

        paciente_existente = paciente_query.first()

        if paciente_existente:
            afiliado_existente = cls.normalizar_num_afiliado(paciente_existente.num_obra_social)
            # Regla 1: Mismo DNI no puede tener diferente número de afiliado
            if afiliado_existente and afiliado_existente.lower() != afiliado_ingresado.lower():
                raise ValidationError({
                    field_error_key: (
                        f"Datos inválidos: El paciente con DNI {dni} ya se encuentra registrado "
                        f"con el número de afiliado '{afiliado_existente}'. "
                        f"No coincide con el número ingresado '{afiliado_ingresado}'."
                    )
                })

        # Regla 2: Número de afiliado duplicado en otro paciente (distinto DNI)
        otros_pacientes = Paciente.objects.filter(is_deleted=False).exclude(dni=dni)
        if exclude_paciente_id:
            otros_pacientes = otros_pacientes.exclude(id_paciente=exclude_paciente_id)

        for otro in otros_pacientes.only('id_paciente', 'dni', 'nombre', 'apellidos', 'num_obra_social'):
            otro_afiliado = cls.normalizar_num_afiliado(otro.num_obra_social)
            if otro_afiliado and otro_afiliado.lower() == afiliado_ingresado.lower():
                raise ValidationError({
                    field_error_key: (
                        f"Datos inválidos: El número de afiliado '{afiliado_ingresado}' ya se encuentra "
                        f"registrado para otro paciente (DNI {otro.dni} - {otro.apellidos}, {otro.nombre})."
                    )
                })

    @classmethod
    def buscar_pacientes(
        cls,
        query: str,
        scope: str = 'all',
        exact: bool = False,
        limit: int = 20,
    ) -> List[Paciente]:
        """
        Búsqueda unificada de pacientes por DNI (SQL) y N° de Afiliado (escaneo ligero FLE).
        - `scope='dni'`: búsqueda SQL directa sobre `dni` (exacta si `exact=True`, parcial si `exact=False`).
        - `scope='all'`: combina coincidencias SQL sobre `dni` y escaneo ligero descifrando
          `num_obra_social` con matching normalizado y sin guiones/espacios.
        Retorna los top `limit` pacientes completos ordenados por relevancia.
        """
        q_raw = str(query or '').strip()
        if not q_raw:
            return []

        try:
            limit_val = max(1, min(int(limit), 100))
        except (ValueError, TypeError):
            limit_val = 20

        scope_norm = str(scope or 'all').strip().lower()
        if scope_norm not in ('all', 'dni'):
            scope_norm = 'all'

        q_dni = re.sub(r'[.\s]', '', q_raw)
        dni_es_numerico = q_dni.isdigit()

        # Mapa id_paciente -> (prioridad_relevancia, dni)
        candidatos: Dict[int, tuple[int, int]] = {}

        def registrar_candidato(paciente_id: int, dni_val: int, tier: int) -> None:
            actual = candidatos.get(paciente_id)
            if actual is None or tier < actual[0]:
                candidatos[paciente_id] = (tier, dni_val)

        # 1. Búsqueda SQL directa sobre DNI
        if dni_es_numerico:
            qs_dni = Paciente.objects.filter(is_deleted=False)
            if exact:
                qs_dni = qs_dni.filter(dni=int(q_dni))
                for p_id, p_dni in qs_dni.values_list('id_paciente', 'dni')[:limit_val]:
                    registrar_candidato(p_id, p_dni, 0)
            else:
                qs_dni = (
                    qs_dni.annotate(dni_str=Cast('dni', output_field=CharField()))
                    .filter(dni_str__icontains=q_dni)
                    .values_list('id_paciente', 'dni', 'dni_str')
                )
                for p_id, p_dni, dni_str in qs_dni:
                    if dni_str == q_dni:
                        tier = 0
                    elif dni_str.startswith(q_dni):
                        tier = 2
                    else:
                        tier = 4
                    registrar_candidato(p_id, p_dni, tier)

        # 2. Si scope == 'all', escanear num_obra_social (Fernet FLE)
        if scope_norm == 'all':
            q_raw_lower = q_raw.lower()
            q_norm_lower = cls.normalizar_num_afiliado(q_raw).lower()
            q_compact = re.sub(r'[^a-z0-9]', '', q_raw_lower)

            for p in Paciente.objects.filter(is_deleted=False).only('id_paciente', 'dni', 'num_obra_social'):
                afiliado_norm = cls.normalizar_num_afiliado(p.num_obra_social).lower()
                if not afiliado_norm:
                    continue
                afiliado_compact = re.sub(r'[^a-z0-9]', '', afiliado_norm)

                if exact:
                    es_match = (
                        afiliado_norm == q_raw_lower
                        or afiliado_norm == q_norm_lower
                        or (bool(q_compact) and afiliado_compact == q_compact)
                    )
                    if es_match:
                        registrar_candidato(p.id_paciente, p.dni, 1)
                else:
                    if (
                        afiliado_norm == q_raw_lower
                        or afiliado_norm == q_norm_lower
                        or (bool(q_compact) and afiliado_compact == q_compact)
                    ):
                        registrar_candidato(p.id_paciente, p.dni, 1)
                    elif (
                        afiliado_norm.startswith(q_raw_lower)
                        or afiliado_norm.startswith(q_norm_lower)
                        or (bool(q_compact) and afiliado_compact.startswith(q_compact))
                    ):
                        registrar_candidato(p.id_paciente, p.dni, 3)
                    elif (
                        q_raw_lower in afiliado_norm
                        or q_norm_lower in afiliado_norm
                        or (bool(q_compact) and q_compact in afiliado_compact)
                    ):
                        registrar_candidato(p.id_paciente, p.dni, 5)

        if not candidatos:
            return []

        ids_ordenados = [
            p_id
            for p_id, _ in sorted(candidatos.items(), key=lambda item: (item[1][0], item[1][1]))[:limit_val]
        ]
        pacientes_por_id = {
            p.id_paciente: p
            for p in Paciente.objects.filter(id_paciente__in=ids_ordenados)
        }
        return [pacientes_por_id[p_id] for p_id in ids_ordenados if p_id in pacientes_por_id]

    @classmethod
    def resolver_o_crear_paciente_para_ticket(cls, paciente_datos: Dict[str, Any]) -> Paciente:
        """
        Resuelve un paciente preexistente o crea uno nuevo a partir del payload de ticket,
        aplicando validación estricta de consistencia de DNI y Afiliado.
        """
        dni_raw = paciente_datos.get('dni')
        if not dni_raw:
            raise ValidationError({
                'paciente_datos': "El campo 'dni' es requerido dentro de paciente_datos."
            })

        try:
            dni_val = int(str(dni_raw).replace('.', '').strip())
        except (ValueError, TypeError):
            raise ValidationError({
                'paciente_datos': "El DNI proporcionado debe ser numérico."
            })

        num_afiliado_ingresado = cls.normalizar_num_afiliado(paciente_datos.get('num_obra_social', ''))

        # Ejecutar validaciones de integridad (incluye obligatoriedad de num_obra_social)
        cls.validar_consistencia_afiliado_y_dni(
            dni=dni_val,
            num_obra_social=num_afiliado_ingresado,
            field_error_key='paciente_datos'
        )

        paciente_existente = Paciente.objects.filter(dni=dni_val, is_deleted=False).first()
        if paciente_existente:
            return paciente_existente

        # Si no existe, crear el nuevo registro
        return Paciente.objects.create(
            dni=dni_val,
            nombre=str(paciente_datos.get('nombre', 'Sin Nombre')).strip(),
            apellidos=str(paciente_datos.get('apellidos', 'Sin Apellido')).strip(),
            obra_social=str(paciente_datos.get('obra_social', 'Particular')).strip(),
            num_obra_social=num_afiliado_ingresado
        )


__all__ = ['PatientService']
