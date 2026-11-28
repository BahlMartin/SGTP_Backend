"""
Comando de gestión idempotente para:
1. Aplicar borrado lógico (soft-delete) a los 24 pacientes objetivo (Grupo A + Grupo B,
   excluyendo explícitamente los IDs 170 y 80) y sus tickets asociados.
2. Normalizar el campo cifrado FLE `num_obra_social` en los pacientes activos restantes
   usando `PatientService.normalizar_num_afiliado`.
3. Verificar que las tablas de OCR y Estudios permanecen intactas antes y después.
"""
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from app.models.box import AsignacionesBox
from app.models.patient import Paciente
from app.models.studies import (
    CalibracionComparadorVisual,
    EstudioAliasAprendido,
    Estudios,
    FeedbackComparacionTrazo,
    PerfilEstudioPatron,
    RecorteEstudio,
    RecorteImagenEstudio,
)
from app.models.ticket import Ticket
from app.services.patient_service import PatientService


TARGET_SOFT_DELETE_IDS = [
    28, 57, 84, 58, 59, 60, 62, 63, 64, 65, 61, 161,
    159, 160, 81, 162, 74, 79, 183, 70, 71, 75, 83, 178,
]

OCR_ESTUDIOS_MODELS = (
    ('RecorteImagenEstudio', RecorteImagenEstudio),
    ('PerfilEstudioPatron', PerfilEstudioPatron),
    ('CalibracionComparadorVisual', CalibracionComparadorVisual),
    ('RecorteEstudio', RecorteEstudio),
    ('EstudioAliasAprendido', EstudioAliasAprendido),
    ('FeedbackComparacionTrazo', FeedbackComparacionTrazo),
    ('Estudios', Estudios),
)


class Command(BaseCommand):
    help = (
        "Normaliza num_obra_social en pacientes activos y aplica soft-delete a los "
        "24 pacientes objetivo y sus tickets, verificando integridad OCR/Estudios."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='Simula el proceso sin modificar la base de datos (por defecto si no se pasa --apply).',
        )
        parser.add_argument(
            '--apply',
            action='store_true',
            help='Aplica el soft-delete y la normalización dentro de una transacción atómica.',
        )

    @staticmethod
    def _capture_ocr_estudios_counts() -> dict[str, int]:
        return {name: model.objects.count() for name, model in OCR_ESTUDIOS_MODELS}

    def handle(self, *args, **options):
        assert 170 not in TARGET_SOFT_DELETE_IDS and 80 not in TARGET_SOFT_DELETE_IDS, (
            "Los pacientes 170 y 80 nunca deben estar en TARGET_SOFT_DELETE_IDS."
        )

        if options.get('dry_run') and options.get('apply'):
            raise CommandError("No se puede combinar --dry-run y --apply en la misma ejecución.")

        apply_changes = bool(options.get('apply'))
        mode_label = "APPLY" if apply_changes else "DRY-RUN"

        before_ocr_counts = self._capture_ocr_estudios_counts()

        open_box_assignments = AsignacionesBox.objects.filter(
            ticket__paciente_id__in=TARGET_SOFT_DELETE_IDS,
            fecha_hora_final__isnull=True,
        ).count()
        if open_box_assignments != 0:
            raise CommandError(
                f"Abortado: existen {open_box_assignments} asignaciones de box abiertas "
                f"para los pacientes objetivo."
            )

        target_patients_qs = Paciente.objects.filter(
            id_paciente__in=TARGET_SOFT_DELETE_IDS,
            is_deleted=False,
        )
        target_tickets_qs = Ticket.objects.filter(
            paciente_id__in=TARGET_SOFT_DELETE_IDS,
            is_deleted=False,
        )
        target_patients_count = target_patients_qs.count()
        target_tickets_count = target_tickets_qs.count()

        remaining_patients = list(
            Paciente.objects.filter(is_deleted=False)
            .exclude(id_paciente__in=TARGET_SOFT_DELETE_IDS)
            .order_by('id_paciente')
        )

        empty_ids: list[int] = []
        seen_normalized: dict[str, int] = {}
        collisions: list[tuple[int, int, str]] = []
        patients_to_update: list[tuple[Paciente, str]] = []

        for paciente in remaining_patients:
            norm = PatientService.normalizar_num_afiliado(paciente.num_obra_social)
            if not norm:
                empty_ids.append(paciente.id_paciente)
                continue

            norm_key = norm.lower()
            if norm_key in seen_normalized:
                collisions.append((seen_normalized[norm_key], paciente.id_paciente, norm))
            else:
                seen_normalized[norm_key] = paciente.id_paciente

            if str(paciente.num_obra_social or '').strip() != norm:
                patients_to_update.append((paciente, norm))

        if empty_ids:
            raise CommandError(
                f"Abortado: {len(empty_ids)} pacientes activos quedarían con num_obra_social vacío: {empty_ids}"
            )
        if collisions:
            raise CommandError(
                f"Abortado: se detectaron {len(collisions)} colisiones de num_obra_social: {collisions}"
            )

        self.stdout.write(f"[{mode_label}] Resumen previo:")
        self.stdout.write(f"  - AsignacionesBox abiertas en target: {open_box_assignments}")
        self.stdout.write(f"  - Pacientes activos a soft-delete: {target_patients_count}")
        self.stdout.write(f"  - Tickets activos a soft-delete: {target_tickets_count}")
        self.stdout.write(f"  - Pacientes activos restantes: {len(remaining_patients)}")
        self.stdout.write(f"  - Pacientes a normalizar: {len(patients_to_update)}")
        self.stdout.write(f"  - Colisiones: {len(collisions)} | Vacíos: {len(empty_ids)}")
        self.stdout.write(f"  - Conteos OCR/Estudios (antes): {before_ocr_counts}")

        if not apply_changes:
            self.stdout.write(
                self.style.NOTICE("[DRY-RUN] Simulación completada sin modificaciones en BD.")
            )
            return

        with transaction.atomic():
            tickets_updated = Ticket.objects.filter(
                paciente_id__in=TARGET_SOFT_DELETE_IDS
            ).update(is_deleted=True)
            patients_updated = Paciente.objects.filter(
                id_paciente__in=TARGET_SOFT_DELETE_IDS
            ).update(is_deleted=True)

            normalized_updated = 0
            for paciente, norm in patients_to_update:
                paciente.num_obra_social = norm
                paciente.save(update_fields=['num_obra_social'])
                normalized_updated += 1

            after_ocr_counts = self._capture_ocr_estudios_counts()
            if after_ocr_counts != before_ocr_counts:
                raise CommandError(
                    "Abortado y revertido: cambiaron los conteos de OCR/Estudios. "
                    f"Antes={before_ocr_counts}, Después={after_ocr_counts}"
                )

        self.stdout.write(
            self.style.SUCCESS(
                f"[APPLY] Completado exitosamente: {patients_updated} pacientes soft-deleted, "
                f"{tickets_updated} tickets soft-deleted, "
                f"{normalized_updated} pacientes normalizados (de {len(remaining_patients)} restantes)."
            )
        )
        self.stdout.write(f"  - Conteos OCR/Estudios verificados (idénticos): {after_ocr_counts}")
