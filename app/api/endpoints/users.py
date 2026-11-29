"""
Controlador de Endpoints para Gestión de Usuarios / Personal Asistencial y Habilitaciones.
"""
from datetime import datetime, timedelta, time
from django.db import transaction
from django.urls import path, include
from rest_framework import viewsets, status
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response
from rest_framework.routers import DefaultRouter

from app.models.user import Personal, RolPersonal, HabilitacionHoraria, PlanificacionHorasExtras
from app.schemas.user import PersonalSerializer, HabilitacionHorariaSerializer, PlanificacionHorasExtrasSerializer
from app.services.auth_service import AuthenticationService
from app.services.audit_service import AuditService
from app.models.audit import AccionAuditoria, ResultadoAuditoria
from app.services.websocket_notifier import notificar_cambio_estado_personal
from app.core.permissions import JerarquiaCreacionPersonalPermission, IsJefaRole

from rest_framework.permissions import IsAuthenticated
from app.core.permissions import IsJefaRole, IsSecretariaOrJefa, IsAdminRole 
from app.core.permissions import JerarquiaCreacionPersonalPermission, IsSecretariaOrJefa


class PersonalViewSet(viewsets.ModelViewSet):
    """
    Gestión de Personal Hospitalario con jerarquía estricta RBAC:
    - Jefa solo puede gestionar Admisión, Box y Secretaría.
    - Admin puede gestionar todas las cuentas.
    - Secretaría puede consultar el listado.
    """
    queryset = Personal.objects.filter(activo=True).order_by('apellidos', 'nombre')
    serializer_class = PersonalSerializer

    def get_permissions(self):
        """
        Sobrescribe los permisos por defecto para dar acceso de solo lectura a Secretaría.
        """
        if self.action in ['list', 'retrieve']:
            # Secretaría, Jefa o Admin pueden ver la lista o detalles de usuarios
            permission_classes = [IsAuthenticated, IsSecretariaOrJefa]
        else:
            # Para crear, actualizar o eliminar, se mantiene la restricción estricta
            permission_classes = [IsAuthenticated, JerarquiaCreacionPersonalPermission]
        
        return [permission() for permission in permission_classes]

    def get_queryset(self):
        if self.action == 'reactivar':
            return Personal.objects.all().order_by('apellidos', 'nombre')
        qs = Personal.objects.all().order_by('apellidos', 'nombre')
        incluir_inactivos = self.request.query_params.get('incluir_inactivos', 'false').lower() == 'true'
        if not incluir_inactivos:
            qs = qs.filter(activo=True)
        return qs

    def perform_create(self, serializer: PersonalSerializer) -> None:
        serializer.instance = AuthenticationService.crear_personal(
            datos=dict(serializer.validated_data),
            creador=self.request.user
        )

    def perform_update(self, serializer: PersonalSerializer) -> None:
        actor = self.request.user
        instance = serializer.instance
        rol_anterior = instance.rol
        activo_anterior = instance.activo
        nuevo_rol = serializer.validated_data.get('rol', rol_anterior)
        cambia_rol = 'rol' in serializer.validated_data and nuevo_rol != rol_anterior
        cambia_password = bool(serializer.validated_data.get('password'))
        cambia_activo = 'activo' in serializer.validated_data and serializer.validated_data['activo'] != activo_anterior

        if instance.pk == actor.pk and cambia_rol:
            raise PermissionDenied("No puede modificar su propio rol operativo.")

        if getattr(actor, 'rol', None) == RolPersonal.JEFA:
            if rol_anterior in (RolPersonal.ADMIN, RolPersonal.JEFA):
                raise PermissionDenied(
                    "Restricción RBAC: La Jefa no puede modificar cuentas de Administrador o Jefatura."
                )
            if nuevo_rol in (RolPersonal.ADMIN, RolPersonal.JEFA):
                raise PermissionDenied(
                    "Restricción RBAC: Una Jefa no puede asignar el rol 'Admin' o 'Jefa'."
                )

        instance = serializer.save()

        if cambia_rol or (cambia_activo and not instance.activo):
            AuthenticationService.invalidar_accesos_usuario(instance)

        cambios = []
        if cambia_rol:
            cambios.append({'campo': 'rol', 'antes': rol_anterior, 'despues': instance.rol})
        if cambia_activo:
            cambios.append({'campo': 'activo', 'antes': str(activo_anterior), 'despues': str(instance.activo)})
        if cambia_password:
            cambios.append({'campo': 'password', 'antes': '***', 'despues': '*** (actualizada)'})

        notificar_cambio_estado_personal(instance, accion='ACTUALIZADO')
        AuditService.registrar_evento(
            accion=AccionAuditoria.USUARIO_EDITADO,
            usuario=self.request.user,
            resultado=ResultadoAuditoria.EXITO,
            descripcion=f'Modificación de perfil: {instance.nombre} {instance.apellidos} ({instance.email})',
            entidad_tipo='Personal',
            entidad_id=instance.pk,
            cambios=cambios,
            metadata={
                'rol': instance.rol,
                'cambio_rol': cambia_rol,
                'cambio_activo': cambia_activo,
                'cambio_password': cambia_password,
            },
            request=self.request
        )

    def perform_destroy(self, instance: Personal) -> None:
        """Aplica borrado lógico (Soft-Delete) desactivando la cuenta del personal e invalidando accesos."""
        instance.delete()
        notificar_cambio_estado_personal(instance, accion='ELIMINADO')
        AuditService.registrar_evento(
            accion=AccionAuditoria.USUARIO_BLOQUEADO,
            usuario=self.request.user,
            resultado=ResultadoAuditoria.EXITO,
            descripcion=f'Baja lógica de personal: {instance.email} ({instance.rol})',
            entidad_tipo='Personal',
            entidad_id=instance.pk,
            metadata={'rol': instance.rol, 'email': instance.email, 'baja_logica': True},
            request=self.request,
        )

    @action(detail=True, methods=['patch'], url_path='reactivar')
    def reactivar(self, request, pk=None) -> Response:
        """Endpoint para reactivar una cuenta de personal previamente desactivada."""
        instance = self.get_object()
        instance.restore()
        notificar_cambio_estado_personal(instance, accion='REACTIVADO')
        serializer = self.get_serializer(instance)
        AuditService.registrar_evento(
            accion=AccionAuditoria.USUARIO_REACTIVADO,
            usuario=request.user,
            resultado=ResultadoAuditoria.EXITO,
            descripcion=f'Reactivación de cuenta: {instance.nombre} {instance.apellidos} ({instance.email})',
            entidad_tipo='Personal',
            entidad_id=instance.pk,
            metadata={'rol': instance.rol},
            request=request
        )
        return Response(
            {
                "detail": f"Personal '{instance.nombre} {instance.apellidos}' reactivado exitosamente.",
                "personal": serializer.data
            },
            status=status.HTTP_200_OK
        )


class HabilitacionHorariaViewSet(viewsets.ModelViewSet):
    """
    Gestión de autorizaciones de horas extras aprobadas por Jefa o Admin.
    Implementa borrado lógico (Soft-Delete) desactivando la habilitación horaria.
    """
    queryset = HabilitacionHoraria.objects.filter(activa=True).select_related('personal', 'aprobado_por').order_by('-fecha')
    serializer_class = HabilitacionHorariaSerializer
    permission_classes = [IsJefaRole]

    def get_queryset(self):
        qs = HabilitacionHoraria.objects.select_related('personal', 'aprobado_por').order_by('-fecha')
        incluir_inactivas = self.request.query_params.get('incluir_inactivas', 'false').lower() == 'true'
        if not incluir_inactivas and self.action != 'reactivar':
            qs = qs.filter(activa=True)

        personal_id = self.request.query_params.get('personal')
        if personal_id:
            qs = qs.filter(personal_id=personal_id)

        fecha = self.request.query_params.get('fecha')
        if fecha:
            qs = qs.filter(fecha=fecha)

        anio = self.request.query_params.get('anio')
        if anio:
            qs = qs.filter(fecha__year=anio)

        mes = self.request.query_params.get('mes')
        if mes:
            qs = qs.filter(fecha__month=mes)

        return qs

    def create(self, request, *args, **kwargs):
        """
        Permite la creación de habilitaciones horarias.
        Si la franja horaria cruza la medianoche (hora_inicio >= hora_fin),
        desglosa automáticamente en dos habilitaciones correlativas:
        - Tramo 1 (Día D): hora_inicio a 23:59:59
        - Tramo 2 (Día D+1): 00:00:00 a hora_fin
        """
        hora_inicio_str = request.data.get('hora_inicio')
        hora_fin_str = request.data.get('hora_fin')
        fecha_str = request.data.get('fecha')

        if not hora_inicio_str or not hora_fin_str or not fecha_str:
            return super().create(request, *args, **kwargs)

        h_ini = str(hora_inicio_str)[:5]
        h_fin = str(hora_fin_str)[:5]

        if h_ini >= h_fin:
            fecha_d1 = datetime.strptime(str(fecha_str)[:10], '%Y-%m-%d').date()
            fecha_d2 = fecha_d1 + timedelta(days=1)
            personal_id = request.data.get('personal')
            motivo = request.data.get('motivo', 'Extensión nocturna extraordinaria')

            with transaction.atomic():
                hab1 = HabilitacionHoraria(
                    personal_id=personal_id,
                    aprobado_por=request.user,
                    fecha=fecha_d1,
                    hora_inicio=f"{h_ini}:00" if len(h_ini) == 5 else hora_inicio_str,
                    hora_fin='23:59:59',
                    motivo=f"{motivo} (Tramo 1/2)",
                    activa=True
                )
                hab1.clean()
                hab1.save()

                hab2 = HabilitacionHoraria(
                    personal_id=personal_id,
                    aprobado_por=request.user,
                    fecha=fecha_d2,
                    hora_inicio='00:00:00',
                    hora_fin=f"{h_fin}:00" if len(h_fin) == 5 else hora_fin_str,
                    motivo=f"{motivo} (Tramo 2/2)",
                    activa=True
                )
                hab2.clean()
                hab2.save()

            notificar_cambio_estado_personal(accion='HABILITACION_HORARIA_CREADA')
            AuditService.registrar_evento(
                accion=AccionAuditoria.HABILITACION_HORARIA_CREADA,
                usuario=request.user,
                resultado=ResultadoAuditoria.EXITO,
                descripcion=f'Habilitación horaria nocturna autorizada para {hab1.personal.email} ({fecha_d1})',
                entidad_tipo='HabilitacionHoraria',
                entidad_id=hab1.pk,
                metadata={
                    'personal': hab1.personal.email,
                    'fecha': str(fecha_d1),
                    'nocturna': True,
                    'tramos': [hab1.pk, hab2.pk],
                },
                request=request,
            )
            serializer1 = self.get_serializer(hab1)
            serializer2 = self.get_serializer(hab2)
            return Response(
                {
                    "detail": "Extensión nocturna autorizada en 2 tramos correlativos (ambos días marcados).",
                    "tramos": [serializer1.data, serializer2.data]
                },
                status=status.HTTP_201_CREATED
            )

        return super().create(request, *args, **kwargs)

    def perform_create(self, serializer: HabilitacionHorariaSerializer) -> None:
        inst = serializer.save(aprobado_por=self.request.user)
        notificar_cambio_estado_personal(inst.personal, accion='HABILITACION_HORARIA_CREADA')
        AuditService.registrar_evento(
            accion=AccionAuditoria.HABILITACION_HORARIA_CREADA,
            usuario=self.request.user,
            resultado=ResultadoAuditoria.EXITO,
            descripcion=f'Habilitación horaria autorizada para {inst.personal.email} ({inst.fecha})',
            entidad_tipo='HabilitacionHoraria',
            entidad_id=inst.pk,
            metadata={
                'personal': inst.personal.email,
                'fecha': str(inst.fecha),
                'hora_inicio': str(inst.hora_inicio),
                'hora_fin': str(inst.hora_fin)
            },
            request=self.request
        )

    def perform_destroy(self, instance: HabilitacionHoraria) -> None:
        """Aplica borrado lógico (Soft-Delete) desactivando la habilitación horaria."""
        instance.delete()
        notificar_cambio_estado_personal(instance.personal, accion='HABILITACION_HORARIA_REVOCADA')
        AuditService.registrar_evento(
            accion=AccionAuditoria.HABILITACION_HORARIA_REVOCADA,
            usuario=self.request.user,
            resultado=ResultadoAuditoria.EXITO,
            descripcion=f'Revocación de habilitación horaria de {instance.personal.email} ({instance.fecha})',
            entidad_tipo='HabilitacionHoraria',
            entidad_id=instance.pk,
            metadata={'personal': instance.personal.email, 'fecha': str(instance.fecha)},
            request=self.request
        )

    @action(detail=True, methods=['patch'], url_path='reactivar')
    def reactivar(self, request, pk=None) -> Response:
        """Endpoint para reactivar una habilitación horaria previamente revocada."""
        instance = self.get_object()
        instance.restore()
        notificar_cambio_estado_personal(instance.personal, accion='HABILITACION_HORARIA_REACTIVADA')
        AuditService.registrar_evento(
            accion=AccionAuditoria.HABILITACION_HORARIA_CREADA,
            usuario=request.user,
            resultado=ResultadoAuditoria.EXITO,
            descripcion=f'Reactivación de habilitación horaria de {instance.personal.email} ({instance.fecha})',
            entidad_tipo='HabilitacionHoraria',
            entidad_id=instance.pk,
            metadata={'personal': instance.personal.email, 'fecha': str(instance.fecha), 'reactivada': True},
            request=request,
        )
        serializer = self.get_serializer(instance)
        return Response(
            {
                "detail": "Habilitación horaria reactivada exitosamente.",
                "habilitacion": serializer.data
            },
            status=status.HTTP_200_OK
        )

    @action(detail=False, methods=['post'], url_path='revocar-lote')
    def revocar_lote(self, request) -> Response:
        """
        Endpoint atómico y transaccional para revocar habilitaciones horarias masivas:
        Alcances soportados:
        - 'todas': Revoca todas las habilitaciones activas de un mes (o históricas) para un personal.
        - 'semana': Revoca todas las habilitaciones de la semana asistencial que contiene a 'fecha'.
        - 'rango': Revoca todas las habilitaciones entre 'fecha_desde' y 'fecha_hasta'.
        - 'dia': Revoca todas las habilitaciones de una 'fecha' específica.
        - 'ids': Revoca la lista explícita de IDs en 'ids'.
        """
        personal_id_raw = request.data.get('personal_id')
        alcance = request.data.get('alcance', 'dia')

        try:
            personal_id = int(personal_id_raw)
        except (TypeError, ValueError):
            return Response(
                {"error": "El parámetro 'personal_id' es obligatorio y debe ser numérico."},
                status=status.HTTP_400_BAD_REQUEST
            )

        qs = HabilitacionHoraria.objects.filter(personal_id=personal_id, activa=True)

        if alcance == 'todas':
            anio = request.data.get('anio')
            mes = request.data.get('mes')
            try:
                if anio is not None and str(anio).strip() != '':
                    qs = qs.filter(fecha__year=int(anio))
                if mes is not None and str(mes).strip() != '':
                    mes_int = int(mes)
                    if not (1 <= mes_int <= 12):
                        raise ValueError("Mes fuera de rango")
                    qs = qs.filter(fecha__month=mes_int)
            except (TypeError, ValueError):
                return Response(
                    {"error": "Los parámetros 'anio' y 'mes' deben ser numéricos válidos."},
                    status=status.HTTP_400_BAD_REQUEST
                )
        elif alcance == 'semana':
            fecha_str = request.data.get('fecha')
            if not fecha_str:
                return Response(
                    {"error": "Debe especificar 'fecha' para alcance de semana."},
                    status=status.HTTP_400_BAD_REQUEST
                )
            try:
                fecha_ref = datetime.strptime(str(fecha_str)[:10], '%Y-%m-%d').date()
            except (TypeError, ValueError):
                return Response(
                    {"error": "Formato de 'fecha' inválido. Use YYYY-MM-DD."},
                    status=status.HTTP_400_BAD_REQUEST
                )
            dia_semana = fecha_ref.weekday()  # 0 = Lunes, 6 = Domingo
            lunes = fecha_ref - timedelta(days=dia_semana)
            domingo = lunes + timedelta(days=6)
            qs = qs.filter(fecha__range=[lunes, domingo])
        elif alcance == 'rango':
            fecha_desde_raw = request.data.get('fecha_desde')
            fecha_hasta_raw = request.data.get('fecha_hasta')
            if not fecha_desde_raw or not fecha_hasta_raw:
                return Response(
                    {"error": "Debe especificar 'fecha_desde' y 'fecha_hasta'."},
                    status=status.HTTP_400_BAD_REQUEST
                )
            try:
                fecha_desde = datetime.strptime(str(fecha_desde_raw)[:10], '%Y-%m-%d').date()
                fecha_hasta = datetime.strptime(str(fecha_hasta_raw)[:10], '%Y-%m-%d').date()
            except (TypeError, ValueError):
                return Response(
                    {"error": "Formato de 'fecha_desde'/'fecha_hasta' inválido. Use YYYY-MM-DD."},
                    status=status.HTTP_400_BAD_REQUEST
                )
            qs = qs.filter(fecha__range=[fecha_desde, fecha_hasta])
        elif alcance == 'dia':
            fecha_str = request.data.get('fecha')
            if not fecha_str:
                return Response(
                    {"error": "Debe especificar 'fecha'."},
                    status=status.HTTP_400_BAD_REQUEST
                )
            try:
                fecha_dia = datetime.strptime(str(fecha_str)[:10], '%Y-%m-%d').date()
            except (TypeError, ValueError):
                return Response(
                    {"error": "Formato de 'fecha' inválido. Use YYYY-MM-DD."},
                    status=status.HTTP_400_BAD_REQUEST
                )
            qs = qs.filter(fecha=fecha_dia)
        elif alcance == 'ids':
            ids_raw = request.data.get('ids', [])
            if not isinstance(ids_raw, list) or not ids_raw or len(ids_raw) > 500:
                return Response(
                    {"error": "Debe proveer una lista válida y no vacía de 'ids' (máx. 500)."},
                    status=status.HTTP_400_BAD_REQUEST
                )
            try:
                ids = [int(i) for i in ids_raw]
            except (TypeError, ValueError):
                return Response(
                    {"error": "Todos los elementos de 'ids' deben ser enteros válidos."},
                    status=status.HTTP_400_BAD_REQUEST
                )
            qs = qs.filter(id__in=ids)
        else:
            return Response(
                {"error": f"Alcance '{alcance}' no soportado."},
                status=status.HTTP_400_BAD_REQUEST
            )

        with transaction.atomic():
            habilitaciones = list(qs)
            count = len(habilitaciones)
            if count == 0:
                return Response(
                    {
                        "detail": "No se encontraron habilitaciones horarias activas para el criterio seleccionado.",
                        "revocadas_count": 0,
                        "alcance": alcance
                    },
                    status=status.HTTP_200_OK
                )

            planificaciones_afectadas = set()
            for hab in habilitaciones:
                if hab.planificacion_id:
                    planificaciones_afectadas.add(hab.planificacion)
                hab.delete()

            for plan in planificaciones_afectadas:
                habs_restantes = plan.habilitaciones_diarias.filter(activa=True)
                total_horas = 0.0
                for h in habs_restantes:
                    h_ini = h.hora_inicio.hour + h.hora_inicio.minute / 60.0
                    h_fin = h.hora_fin.hour + h.hora_fin.minute / 60.0
                    total_horas += max(0.0, h_fin - h_ini)
                plan.total_horas_mensual = round(total_horas, 2)
                plan.save(update_fields=['total_horas_mensual'])

        notificar_cambio_estado_personal(accion='HABILITACION_HORARIA_REVOCADA_LOTE')
        AuditService.registrar_evento(
            accion=AccionAuditoria.HABILITACION_HORARIA_REVOCADA,
            usuario=request.user,
            resultado=ResultadoAuditoria.EXITO,
            descripcion=f'Revocación en lote ({count} habilitaciones, alcance={alcance})',
            entidad_tipo='HabilitacionHoraria',
            entidad_id=str(personal_id),
            metadata={'personal_id': personal_id, 'revocadas_count': count, 'alcance': alcance},
            request=request,
        )
        return Response(
            {
                "detail": f"Se revocaron exitosamente {count} autorizaciones de horas extras.",
                "revocadas_count": count,
                "alcance": alcance
            },
            status=status.HTTP_200_OK
        )


class PlanificacionHorasExtrasViewSet(viewsets.ModelViewSet):
    """
    Gestión de planificaciones mensuales de horas extras aprobadas por Jefa o Admin.
    """
    queryset = PlanificacionHorasExtras.objects.filter(activa=True).select_related('personal', 'aprobado_por').order_by('-anio', '-mes')
    serializer_class = PlanificacionHorasExtrasSerializer
    permission_classes = [IsJefaRole]

    def get_queryset(self):
        qs = PlanificacionHorasExtras.objects.select_related('personal', 'aprobado_por').order_by('-anio', '-mes')
        incluir_inactivas = self.request.query_params.get('incluir_inactivas', 'false').lower() == 'true'
        if not incluir_inactivas:
            qs = qs.filter(activa=True)

        personal_id = self.request.query_params.get('personal')
        if personal_id:
            qs = qs.filter(personal_id=personal_id)

        anio = self.request.query_params.get('anio')
        if anio:
            qs = qs.filter(anio=anio)

        mes = self.request.query_params.get('mes')
        if mes:
            qs = qs.filter(mes=mes)

        return qs

    def perform_create(self, serializer: PlanificacionHorasExtrasSerializer) -> None:
        inst = serializer.save(aprobado_por=self.request.user)
        notificar_cambio_estado_personal(inst.personal, accion='PLANIFICACION_CREADA')
        AuditService.registrar_evento(
            accion=AccionAuditoria.HORAS_EXTRAS_PLANIFICADAS,
            usuario=self.request.user,
            resultado=ResultadoAuditoria.EXITO,
            descripcion=f'Planificación de horas extras para {inst.personal.email} ({inst.mes}/{inst.anio})',
            entidad_tipo='PlanificacionHorasExtras',
            entidad_id=inst.pk,
            metadata={'personal': inst.personal.email, 'anio': inst.anio, 'mes': inst.mes},
            request=self.request
        )


app_name = 'users_endpoints'

router = DefaultRouter()
router.register(r'planificaciones-horas-extras', PlanificacionHorasExtrasViewSet, basename='planificaciones-horas-extras')
router.register(r'habilitaciones-horarias', HabilitacionHorariaViewSet, basename='habilitaciones-horarias')
router.register(r'', PersonalViewSet, basename='users')

urlpatterns = [
    path('', include(router.urls)),
]

__all__ = [
    'PersonalViewSet',
    'HabilitacionHorariaViewSet',
    'PlanificacionHorasExtrasViewSet',
    'router',
    'urlpatterns',
]
