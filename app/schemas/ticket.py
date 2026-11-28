"""
Serializadores DRF y Esquemas para Tickets Asistenciales y Estudios Asociados.
"""
from typing import Any, Dict
from django.core.exceptions import ValidationError as DjangoValidationError
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from app.models.ticket import (
    Ticket,
    TicketEstudios,
    NotificacionAdmision,
    EstadoEstudio,
    OrigenEstudio,
    ClasificacionTriage,
    ConfiguracionSlaTriage,
)
from app.schemas.studies import EstudiosSerializer
from app.schemas.patient import PacienteSerializer
from app.models.patient import Paciente
from app.services.patient_service import PatientService
from app.services.ticket_service import TicketService


class TicketEstudiosSerializer(serializers.ModelSerializer):
    estudio_detalle = EstudiosSerializer(source='estudio', read_only=True)
    modificado_por_nombre = serializers.SerializerMethodField()
    asignacion_box_id = serializers.ReadOnlyField(source='asignacion_box.id')
    estado_etiqueta = serializers.SerializerMethodField()

    class Meta:
        model = TicketEstudios
        fields = [
            'id',
            'estudio',
            'estudio_detalle',
            'estado',
            'origen',
            'asignacion_box_id',
            'motivo_modificacion',
            'modificado_por_nombre',
            'fecha_hora_modificacion',
            'observaciones',
            'etiqueta_impresa',
            'etiqueta_impresa_at',
            'etiqueta_impresa_por',
            'estado_etiqueta',
        ]

    def get_modificado_por_nombre(self, obj: TicketEstudios) -> str:
        if obj.modificado_por:
            return f"{obj.modificado_por.apellidos}, {obj.modificado_por.nombre}"
        return ""

    def get_estado_etiqueta(self, obj: TicketEstudios) -> str:
        if obj.estado == EstadoEstudio.CANCELADO:
            return 'cancelado_box'
        if obj.etiqueta_impresa:
            modificado_despues = bool(
                obj.fecha_hora_modificacion
                and (not obj.etiqueta_impresa_at or obj.fecha_hora_modificacion > obj.etiqueta_impresa_at)
            )
            if not modificado_despues:
                return 'impresa'
        if obj.origen == OrigenEstudio.BOX:
            return 'agregado_box'
        if obj.fecha_hora_modificacion:
            return 'modificado_box'
        return 'pendiente'


class TicketCreateSerializer(serializers.ModelSerializer):
    """
    Serializador de entrada para la emisión de Tickets en Admisión.
    Soporta vincular un paciente existente por ID o crearlo/resolverlo automáticamente
    a partir de 'paciente_datos' ({ dni, nombre, apellidos, obra_social }).
    """
    num_totem = serializers.CharField(max_length=50, required=False, default='')
    reservation_token = serializers.CharField(
        write_only=True,
        required=False,
        allow_blank=True,
        default=''
    )
    paciente = serializers.PrimaryKeyRelatedField(
        queryset=Paciente.objects.all(),
        required=False,
        allow_null=True
    )
    paciente_datos = serializers.DictField(
        required=False,
        write_only=True,
        help_text="Datos del paciente para resolución o alta automática ({ dni, nombre, apellidos, obra_social })"
    )
    estudios_ids = serializers.ListField(
        child=serializers.IntegerField(),
        required=False,
        write_only=True,
        help_text="Lista de IDs de estudios del catálogo a vincular con el ticket"
    )

    class Meta:
        model = Ticket
        fields = [
            'id_ticket',
            'num_totem',
            'reservation_token',
            'paciente',
            'paciente_datos',
            'clasificacion_triage',
            'justificacion_otro',
            'estudios_ids',
        ]
        read_only_fields = ['id_ticket']

    def validate(self, attrs: Dict[str, Any]) -> Dict[str, Any]:
        from django.utils import timezone

        hoy_local = timezone.localdate()
        inicio_dia, fin_dia = TicketService.obtener_rango_dia_art(hoy_local)

        # Normalizar o autogenerar número de tótem en ventana local ART
        raw_num_totem = str(attrs.get('num_totem') or '').strip()
        if raw_num_totem:
            import re
            match = re.match(r'^(Ext|G|Med|Csl)[-\s]?(\d+)$', raw_num_totem, re.IGNORECASE)
            if match:
                prefijo_raw, num_str = match.groups()
                mapa_prefijos = {'ext': 'Ext', 'g': 'G', 'med': 'Med', 'csl': 'Csl'}
                prefijo = mapa_prefijos.get(prefijo_raw.lower(), prefijo_raw.capitalize())
                attrs['num_totem'] = f"{prefijo}-{int(num_str):02d}"
            else:
                attrs['num_totem'] = raw_num_totem
        else:
            count_hoy = Ticket.objects.filter(
                fecha_hora_admision__range=(inicio_dia, fin_dia),
                is_deleted=False,
            ).count() + 1
            candidate = f"T-{count_hoy:03d}"
            while Ticket.objects.filter(
                fecha_hora_admision__range=(inicio_dia, fin_dia),
                is_deleted=False,
                num_totem__iexact=candidate,
            ).exists():
                count_hoy += 1
                candidate = f"T-{count_hoy:03d}"
            attrs['num_totem'] = candidate

        # Validar unicidad diaria en ventana ART (incluyendo Cancelado) y reservas manuales de otro operador
        reservation_token = str(attrs.get('reservation_token') or '').strip()
        try:
            TicketService.validar_unicidad_diaria_num_totem(
                num_totem=attrs['num_totem'],
                reservation_token=reservation_token,
                fecha_consulta=hoy_local,
                exclude_ticket_id=self.instance.pk if self.instance else None,
            )
        except DjangoValidationError as exc:
            detail = exc.message_dict if hasattr(exc, 'message_dict') else {'num_totem': exc.messages}
            raise serializers.ValidationError(detail, code='duplicate_call_number')

        # Resolver o crear paciente si se envió paciente_datos
        paciente = attrs.get('paciente')
        paciente_datos = attrs.get('paciente_datos')

        if not paciente and paciente_datos:
            paciente_instancia = PatientService.resolver_o_crear_paciente_para_ticket(paciente_datos)
            attrs['paciente'] = paciente_instancia
            attrs.pop('paciente_datos', None)
        elif not paciente:
            raise serializers.ValidationError({
                'paciente': "Debe especificar el ID de un paciente existente o proporcionar el objeto 'paciente_datos'."
            })

        triage = attrs.get('clasificacion_triage')
        justificacion = attrs.get('justificacion_otro')

        if triage == ClasificacionTriage.OTRO:
            if not justificacion or not justificacion.strip():
                raise serializers.ValidationError({
                    'justificacion_otro': "La justificación médica es obligatoria cuando la clasificación de triage es 'Otro'."
                })
        return attrs

    def create(self, validated_data: Dict[str, Any]) -> Ticket:
        validated_data.pop('reservation_token', None)
        validated_data.pop('estudios_ids', None)
        validated_data.pop('paciente_datos', None)
        return super().create(validated_data)


class TicketDetailSerializer(serializers.ModelSerializer):
    """
    Serializador completo de salida para despliegue en pantallas y monitores de box.
    """
    paciente_detalle = PacienteSerializer(source='paciente', read_only=True)
    estudios = TicketEstudiosSerializer(many=True, read_only=True)
    box_numero = serializers.ReadOnlyField(source='box_actual.numero')
    personal_admision_nombre = serializers.SerializerMethodField()
    personal_admision_matricula = serializers.SerializerMethodField()
    fecha_estimada_entrega = serializers.SerializerMethodField()
    demora_horas_max = serializers.SerializerMethodField()
    estudio_mayor_demora = serializers.SerializerMethodField()

    class Meta:
        model = Ticket
        fields = [
            'id_ticket',
            'num_totem',
            'fecha_hora_admision',
            'personal_admision',
            'personal_admision_nombre',
            'personal_admision_matricula',
            'paciente',
            'paciente_detalle',
            'clasificacion_triage',
            'justificacion_otro',
            'estado',
            'box_actual',
            'box_numero',
            'estudios',
            'fecha_estimada_entrega',
            'demora_horas_max',
            'estudio_mayor_demora',
            'intentos_llamado',
            'ultimo_llamado_at',
        ]
        read_only_fields = fields

    def get_personal_admision_nombre(self, obj: Ticket) -> str:
        if obj.personal_admision:
            return f"{obj.personal_admision.apellidos}, {obj.personal_admision.nombre}"
        return ""

    def get_personal_admision_matricula(self, obj: Ticket) -> str:
        if obj.personal_admision and obj.personal_admision.matricula:
            return str(obj.personal_admision.matricula)
        return ""

    @extend_schema_field(serializers.DateTimeField(allow_null=True))
    def get_fecha_estimada_entrega(self, obj: Ticket):
        fecha = getattr(obj, 'fecha_estimada_entrega', None)
        if not fecha:
            return None



        return fecha.isoformat() if hasattr(fecha, 'isoformat') else (str(fecha) if fecha else None)

    @extend_schema_field(serializers.IntegerField(allow_null=True))
    def get_demora_horas_max(self, obj: Ticket):
        if not getattr(obj, 'fecha_estimada_entrega', None):
            return None
        from app.services.triage_service import TriageService
        _, max_horas, _ = TriageService.calcular_fecha_estimada_entrega(obj)
        return max_horas

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_estudio_mayor_demora(self, obj: Ticket):
        if not getattr(obj, 'fecha_estimada_entrega', None):
            return None
        from app.services.triage_service import TriageService
        _, _, mayor = TriageService.calcular_fecha_estimada_entrega(obj)
        return mayor



class TicketHistorialDetailSerializer(TicketDetailSerializer):
    """
    Serializador enriquecido para consultas asistenciales de detalle de ticket, historial clínico y auditoría.
    Extrae la trazabilidad de atención en Box (Box y Profesional con matrícula) desde la tabla de asignaciones_box.
    """
    box_numero = serializers.SerializerMethodField()
    personal_box_nombre = serializers.SerializerMethodField()
    personal_box_matricula = serializers.SerializerMethodField()
    fecha_hora_atencion_box = serializers.SerializerMethodField()
    motivo_cierre_box = serializers.SerializerMethodField()
    observaciones_cierre_box = serializers.SerializerMethodField()

    class Meta(TicketDetailSerializer.Meta):
        fields = TicketDetailSerializer.Meta.fields + [
            'personal_box_nombre',
            'personal_box_matricula',
            'fecha_hora_atencion_box',
            'motivo_cierre_box',
            'observaciones_cierre_box',
        ]
        read_only_fields = fields

    def _get_ultima_asignacion(self, obj: Ticket):
        if hasattr(obj, '_prefetched_objects_cache') and 'asignaciones_historial' in obj._prefetched_objects_cache:
            asignaciones = list(obj.asignaciones_historial.all())
            return asignaciones[0] if asignaciones else None
        return obj.asignaciones_historial.select_related('personal', 'box').order_by('-fecha_hora_inicio').first()

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_box_numero(self, obj: Ticket):
        asig = self._get_ultima_asignacion(obj)
        if asig and asig.box:
            return str(asig.box.numero)
        if obj.box_actual:
            return str(obj.box_actual.numero)
        return None

    def get_personal_box_nombre(self, obj: Ticket) -> str:
        asig = self._get_ultima_asignacion(obj)
        if asig and asig.personal:
            return f"{asig.personal.apellidos}, {asig.personal.nombre}"
        return ""

    def get_personal_box_matricula(self, obj: Ticket) -> str:
        asig = self._get_ultima_asignacion(obj)
        if asig and asig.personal and asig.personal.matricula:
            return str(asig.personal.matricula)
        return ""

    @extend_schema_field(serializers.DateTimeField(allow_null=True))
    def get_fecha_hora_atencion_box(self, obj: Ticket):
        asig = self._get_ultima_asignacion(obj)
        return asig.fecha_hora_inicio if asig else None

    def get_motivo_cierre_box(self, obj: Ticket) -> str:
        asig = self._get_ultima_asignacion(obj)
        return asig.motivo_cierre if asig and asig.motivo_cierre else ""

    def get_observaciones_cierre_box(self, obj: Ticket) -> str:
        asig = self._get_ultima_asignacion(obj)
        return asig.observaciones_cierre if asig and getattr(asig, 'observaciones_cierre', None) else ""


# Alias
TicketSerializer = TicketDetailSerializer


class ConfiguracionSlaTriageSerializer(serializers.ModelSerializer):
    nombre_display = serializers.CharField(source='get_clasificacion_triage_display', read_only=True)

    class Meta:
        model = ConfiguracionSlaTriage
        fields = [
            'id',
            'clasificacion_triage',
            'nombre_display',
            'tiempo_objetivo_minutos',
            'descripcion_prioridad',
            'orden',
            'updated_at',
        ]
        read_only_fields = ['id', 'clasificacion_triage', 'nombre_display', 'updated_at']

    def validate_tiempo_objetivo_minutos(self, value):
        if value < 1 or value > 480:
            raise serializers.ValidationError("El tiempo objetivo debe encontrarse entre 1 y 480 minutos (máximo 8 horas).")
        return value


class NotificacionAdmisionSerializer(serializers.ModelSerializer):
    """
    Serializador de notificaciones persistidas Box -> Admisión con datos desencriptados del paciente.
    """
    ticket_id = serializers.SerializerMethodField()
    num_totem = serializers.CharField(source='ticket.num_totem', read_only=True)
    paciente_dni = serializers.SerializerMethodField()
    paciente_nombre = serializers.SerializerMethodField()
    paciente_apellido = serializers.SerializerMethodField()
    actor_nombre = serializers.SerializerMethodField()

    class Meta:
        model = NotificacionAdmision
        fields = [
            'id',
            'ticket_id',
            'num_totem',
            'paciente_dni',
            'paciente_nombre',
            'paciente_apellido',
            'box_numero',
            'actor_nombre',
            'cambios',
            'leida',
            'leida_at',
            'created_at',
        ]
        read_only_fields = fields

    def get_ticket_id(self, obj: NotificacionAdmision) -> str:
        return str(obj.ticket_id)

    def get_paciente_dni(self, obj: NotificacionAdmision) -> str:
        paciente = getattr(getattr(obj, 'ticket', None), 'paciente', None)
        if paciente and paciente.dni is not None:
            return str(paciente.dni)
        return ''

    def get_paciente_nombre(self, obj: NotificacionAdmision) -> str:
        paciente = getattr(getattr(obj, 'ticket', None), 'paciente', None)
        return str(paciente.nombre or '') if paciente else ''

    def get_paciente_apellido(self, obj: NotificacionAdmision) -> str:
        paciente = getattr(getattr(obj, 'ticket', None), 'paciente', None)
        return str(paciente.apellidos or '') if paciente else ''

    def get_actor_nombre(self, obj: NotificacionAdmision) -> str:
        if obj.actor:
            if obj.actor.apellidos and obj.actor.nombre:
                return f"{obj.actor.apellidos}, {obj.actor.nombre}"
            return obj.actor.nombre or obj.actor.email or ''
        return ''


__all__ = [
    'TicketEstudiosSerializer',
    'TicketCreateSerializer',
    'TicketDetailSerializer',
    'TicketHistorialDetailSerializer',
    'TicketSerializer',
    'ConfiguracionSlaTriageSerializer',
    'NotificacionAdmisionSerializer',
]
