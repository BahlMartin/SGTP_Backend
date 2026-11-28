"""
Módulo de Modelos ORM para SGTP Backend.
Centraliza las entidades del sistema: Usuarios, Items (Estudios), Pacientes, Triage y Reportes.
"""
from app.models.common import SoftDeleteModel
from app.models.user import Personal, User, RolPersonal, DiaSemanaChoices, DiaLaboralPersonal
from app.models.shifts import PlanificacionHorasExtras, HabilitacionHoraria, TipoExtensionChoices
from app.models.studies import (
    Estudios,
    Item,
    CatalogItem,
    TipoMuestra,
    Seccion,
    SeccionEstudio,
    EstudioAliasAprendido,
    PerfilEstudioPatron,
    CoocurrenciaEstudio,
    RecorteImagenEstudio,
    RecorteEstudio,
    FeedbackComparacionTrazo,
    CalibracionComparadorVisual,
)
from app.models.patient import Paciente
from app.models.box import (
    Box,
    AsignacionesBox,
    EstadoBox,
    MotivoCierreBox,
)
from app.models.ticket import (
    Ticket,
    TicketEstudios,
    NotificacionAdmision,
    EstadoTicket,
    ClasificacionTriage,
)
from app.models.report import HistorialReporteDiario
from app.models.audit import (
    EventoAuditoria,
    CategoriaAuditoria,
    ResultadoAuditoria,
    AccionAuditoria,
)
from app.models.reception import (
    TurnoRecepcion,
    ReservaNumeroManual,
    EstadoTurnoRecepcion,
    CategoriaTurnoRecepcion,
)
from app.models.monitor import (
    FormatoNombreBox,
    ConfiguracionMonitores,
    SuscripcionPushTurno,
)

__all__ = [
    'SoftDeleteModel',
    'Personal',
    'User',
    'RolPersonal',
    'DiaSemanaChoices',
    'DiaLaboralPersonal',
    'PlanificacionHorasExtras',
    'HabilitacionHoraria',
    'TipoExtensionChoices',
    'Estudios',
    'Item',
    'CatalogItem',
    'TipoMuestra',
    'Seccion',
    'SeccionEstudio',
    'EstudioAliasAprendido',
    'PerfilEstudioPatron',
    'CoocurrenciaEstudio',
    'RecorteImagenEstudio',
    'RecorteEstudio',
    'FeedbackComparacionTrazo',
    'CalibracionComparadorVisual',
    'Paciente',
    'Box',
    'Ticket',
    'TicketEstudios',
    'NotificacionAdmision',
    'AsignacionesBox',
    'EstadoBox',
    'EstadoTicket',
    'ClasificacionTriage',
    'MotivoCierreBox',
    'HistorialReporteDiario',
    'EventoAuditoria',
    'CategoriaAuditoria',
    'ResultadoAuditoria',
    'AccionAuditoria',
    'TurnoRecepcion',
    'ReservaNumeroManual',
    'EstadoTurnoRecepcion',
    'CategoriaTurnoRecepcion',
    'FormatoNombreBox',
    'ConfiguracionMonitores',
    'SuscripcionPushTurno',
]
