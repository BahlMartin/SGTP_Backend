"""
Controlador de Endpoints para Catálogo de Estudios Médicos (Studies).
"""
from django.db.models import Case, IntegerField, Value, When
from django.urls import path, include
from rest_framework import viewsets, filters, permissions
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.routers import DefaultRouter
from rest_framework.permissions import IsAuthenticated
from rapidfuzz import fuzz

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer

from app.models.studies import Estudios, EstudioAliasAprendido, PerfilEstudioPatron
from app.schemas.studies import EstudiosSerializer
from app.core.permissions import IsJefaRole, IsAdmisionBoxOrJefa
from app.services.ocr_service import normalizar_texto_clinico, ALIAS_CLINICOS_MAP


def _study_search_rank(nombre: str, codigo_practica: str, q_norm: str, q_tokens: list[str]) -> tuple:
    """Calcula la tupla de ordenamiento por relevancia para priorizar coincidencias exactas y prefijos."""
    name_norm = normalizar_texto_clinico(nombre)
    code_norm = normalizar_texto_clinico(codigo_practica)
    name_words = name_norm.split()
    match_pos = name_norm.find(q_norm) if (q_norm and q_norm in name_norm) else 9999

    if name_norm == q_norm or (code_norm and code_norm == q_norm):
        tier = 0
    elif name_norm.startswith(f"{q_norm} ") or name_norm.startswith(f"{q_norm}/"):
        tier = 1
    elif name_norm.startswith(q_norm) or (code_norm and code_norm.startswith(q_norm)):
        tier = 2
    elif any(w == q_norm for w in name_words):
        tier = 3
    elif any(w.startswith(q_norm) for w in name_words):
        tier = 4
    elif q_norm in name_norm or (code_norm and q_norm in code_norm):
        tier = 5
    elif len(q_tokens) > 1 and all(tok in name_norm for tok in q_tokens):
        tier = 6
    else:
        tier = 7

    return (tier, match_pos, len(name_norm), name_norm)


class EstudiosViewSet(viewsets.ModelViewSet):
    """
    Gestión del catálogo maestro de estudios bioquímicos.
    Permite búsqueda por texto, código de práctica, alias aprendidos, diccionario clínico y baterías.
    """
    queryset = Estudios.objects.all().order_by('nombre')
    serializer_class = EstudiosSerializer
    filter_backends = [filters.SearchFilter]
    search_fields = ['codigo_practica', 'nombre']

    def filter_queryset(self, queryset):
        search_term = (self.request.query_params.get('search') or '').strip()
        if len(search_term) > 100:
            raise DRFValidationError({'search': 'El parámetro search no puede superar los 100 caracteres.'})
        base_qs = super().filter_queryset(queryset)
        if not search_term:
            return base_qs

        q_norm = normalizar_texto_clinico(search_term)
        if not q_norm:
            return base_qs[:200]
        q_tokens = q_norm.split()

        catalog_rows = list(queryset.values_list('id', 'nombre', 'codigo_practica'))
        rows_by_id = {
            est_id: (est_nombre, est_code)
            for est_id, est_nombre, est_code in catalog_rows
        }

        base_ids = set(base_qs.values_list('id', flat=True))
        normalized_direct_ids = set()
        for est_id, est_nombre, est_code in catalog_rows:
            name_norm = normalizar_texto_clinico(est_nombre)
            code_norm = normalizar_texto_clinico(est_code)
            if (
                q_norm in name_norm
                or (code_norm and q_norm in code_norm)
                or (len(q_tokens) > 1 and all(tok in name_norm for tok in q_tokens))
            ):
                normalized_direct_ids.add(est_id)

        learned_ids = set()
        if len(q_norm) >= 2:
            # 1. Alias aprendidos en EstudioAliasAprendido (substring o fuzzy)
            alias_qs = EstudioAliasAprendido.objects.filter(
                estado_revision__in=['APROBADO', 'APROBADO_AUTOMATICO', 'REVISADO_JEFA'],
                estudio__isnull=False,
            ).values_list('texto_patron', 'estudio_id')

            for patron, est_id in alias_qs:
                patron_norm = normalizar_texto_clinico(patron)
                if not patron_norm:
                    continue
                if q_norm in patron_norm or patron_norm in q_norm:
                    learned_ids.add(est_id)
                elif len(q_norm) >= 3 and len(patron_norm) >= 3:
                    if max(fuzz.ratio(q_norm, patron_norm), fuzz.token_set_ratio(q_norm, patron_norm)) >= 82:
                        learned_ids.add(est_id)

            # 2. Diccionario clínico nuclear (ALIAS_CLINICOS_MAP) sobre nombres normalizados
            mapped_terms = set()
            for alias_key, target_term in ALIAS_CLINICOS_MAP.items():
                if q_norm == alias_key or (len(q_norm) >= 3 and (q_norm in alias_key or alias_key in q_norm)):
                    mapped_terms.add(normalizar_texto_clinico(target_term))

            if mapped_terms:
                for est_id, est_nombre, _est_code in catalog_rows:
                    est_norm = normalizar_texto_clinico(est_nombre)
                    if any(term in est_norm for term in mapped_terms):
                        learned_ids.add(est_id)

            # 3. Baterías / Combos aprendidos o configurados (PerfilEstudioPatron)
            for patron_perfil in PerfilEstudioPatron.objects.filter(activo=True, estado_revision='APROBADO'):
                nombre_norm = normalizar_texto_clinico(patron_perfil.nombre_perfil)
                disps_norm = [normalizar_texto_clinico(d) for d in (patron_perfil.disparadores or [])]
                if q_norm in nombre_norm or any(q_norm in d or (len(d) >= 3 and d in q_norm) for d in disps_norm):
                    for eid in (patron_perfil.estudios_ids or []):
                        if isinstance(eid, int):
                            learned_ids.add(eid)

        candidate_ids = (base_ids | normalized_direct_ids | learned_ids) & set(rows_by_id.keys())
        if not candidate_ids:
            return queryset.none()

        ordered_ids = sorted(
            candidate_ids,
            key=lambda eid: _study_search_rank(rows_by_id[eid][0], rows_by_id[eid][1], q_norm, q_tokens),
        )[:200]

        preserved_order = Case(
            *[When(pk=pk, then=Value(idx)) for idx, pk in enumerate(ordered_ids)],
            default=Value(len(ordered_ids)),
            output_field=IntegerField(),
        )
        return (
            queryset.filter(pk__in=ordered_ids)
            .annotate(_search_rank=preserved_order)
            .order_by('_search_rank', 'nombre')
        )

    def get_permissions(self):
        if self.request.method in permissions.SAFE_METHODS:
            return [IsAuthenticated(), IsAdmisionBoxOrJefa()]
        return [IsAuthenticated(), IsJefaRole()]

    def perform_update(self, serializer):
        estudio = serializer.save()
        # Notificar al monitor operativo y laboratorio si se modifican demoras o datos del estudio
        channel_layer = get_channel_layer()
        if channel_layer:
            payload = {
                'type': 'broadcast_event',
                'payload': {
                    'event': 'LAB_STUDIES_UPDATED',
                    'action': 'STUDY_CONFIG_CHANGED',
                    'estudio_id': estudio.id,
                    'nombre': estudio.nombre,
                    'demora_horas': estudio.demora_horas,
                }
            }
            async_to_sync(channel_layer.group_send)('sgtp_lab_live', payload)
            async_to_sync(channel_layer.group_send)('sgtp_monitor_operativo', payload)


app_name = 'studies_endpoints'

router = DefaultRouter()
router.register(r'', EstudiosViewSet, basename='studies')

urlpatterns = [
    path('', include(router.urls)),
]

__all__ = [
    'EstudiosViewSet',
    'router',
    'urlpatterns',
]
