"""
Tests de Políticas de Autenticación, Bloqueo tras 3 Intentos, Jerarquía RBAC y Restricción Horaria.
"""
from datetime import datetime, time, timedelta
from unittest.mock import patch
from django.core.cache import cache
from django.test import TestCase, RequestFactory
from django.utils import timezone
from django.core.exceptions import PermissionDenied
from django.conf import settings
from rest_framework.test import APIClient

from app.models.user import Personal, RolPersonal, HabilitacionHoraria, DiaLaboralPersonal
from app.services.auth_service import AuthenticationService
from app.middlewares.security import ShiftScheduleRestrictionMiddleware
from django.http import HttpResponse


class AuthenticationRBACTestCase(TestCase):
    def setUp(self):
        cache.clear()
        self.factory = RequestFactory()
        self.client = APIClient()

        self.admin_user = Personal.objects.create_user(
            email='admin@hospital.local',
            password='AdminPassword123!',
            nombre='Admin',
            apellidos='General',
            dni=10101010,
            rol=RolPersonal.ADMIN
        )
        self.jefa_user = Personal.objects.create_user(
            email='jefa@hospital.local',
            password='JefaPassword123!',
            nombre='Elena',
            apellidos='Rios',
            dni=20202020,
            rol=RolPersonal.JEFA
        )
        self.admision_user = Personal.objects.create_user(
            email='operador@hospital.local',
            password='OperadorPass123!',
            nombre='Martin',
            apellidos='Silva',
            dni=30303030,
            rol=RolPersonal.ADMISION,
            inicio_turno=time(8, 0),
            fin_turno=time(16, 0)
        )

    def tearDown(self):
        cache.clear()

    def test_bloqueo_automatico_al_tercer_intento_fallido(self):
        """Al 5to fallo consecutivo desde la misma IP, activa lockout temporal en caché sin bloquear globalmente en BD."""
        for _ in range(4):
            user, err = AuthenticationService.autenticar_personal(
                self.admision_user.email, 'clave_erronea', ip_cliente='10.0.0.10'
            )
            self.assertIsNone(user)
            self.assertEqual(err, AuthenticationService.LOGIN_UNIFORM_ERROR)

        self.admision_user.refresh_from_db()
        self.assertTrue(self.admision_user.activo)

        # 5to fallo activa lockout temporal para (email, 10.0.0.10)
        user, err = AuthenticationService.autenticar_personal(
            self.admision_user.email, 'clave_erronea_5', ip_cliente='10.0.0.10'
        )
        self.assertIsNone(user)
        self.assertEqual(err, AuthenticationService.LOGIN_UNIFORM_ERROR)

        # Incluso con clave correcta desde la misma IP, permanece bloqueado en caché (15 min)
        user_locked, err_locked = AuthenticationService.autenticar_personal(
            self.admision_user.email, 'OperadorPass123!', ip_cliente='10.0.0.10'
        )
        self.assertIsNone(user_locked)
        self.assertEqual(err_locked, AuthenticationService.LOGIN_UNIFORM_ERROR)

        # Desde otra IP legítima NO sufre DoS global
        user_other_ip, err_other_ip = AuthenticationService.autenticar_personal(
            self.admision_user.email, 'OperadorPass123!', ip_cliente='10.0.0.99'
        )
        self.assertIsNotNone(user_other_ip)
        self.assertIsNone(err_other_ip)

    def test_login_view_uniforme_401_y_sin_token_en_json(self):
        """LoginView siempre retorna HTTP 401 uniforme en fallos y nunca expone 'token' en JSON."""
        resp_fail = self.client.post(
            '/app/auth/login/',
            {'email': self.admision_user.email, 'password': 'WrongPassword1!'},
            format='json',
        )
        self.assertEqual(resp_fail.status_code, 401)
        self.assertEqual(resp_fail.data['detail'], AuthenticationService.LOGIN_UNIFORM_ERROR)

        resp_missing = self.client.post(
            '/app/auth/login/',
            {'email': 'noexiste@hospital.local', 'password': 'WrongPassword1!'},
            format='json',
        )
        self.assertEqual(resp_missing.status_code, 401)
        self.assertEqual(resp_missing.data['detail'], AuthenticationService.LOGIN_UNIFORM_ERROR)

        resp_ok = self.client.post(
            '/app/auth/login/',
            {'email': self.jefa_user.email, 'password': 'JefaPassword123!'},
            format='json',
        )
        self.assertEqual(resp_ok.status_code, 200)
        self.assertNotIn('token', resp_ok.data)
        self.assertIn('usuario', resp_ok.data)

        resp_me = self.client.get('/app/auth/session/')
        self.assertEqual(resp_me.status_code, 200)
        self.assertNotIn('token', resp_me.data)
        self.assertIn('usuario', resp_me.data)

    def test_desbloqueo_manual_por_jefa_o_admin(self):
        """Jefa o Admin pueden desbloquear la cuenta."""
        # Forzar bloqueo
        self.admision_user.activo = False
        self.admision_user.cant_intentos = 3
        self.admision_user.save()

        # Desbloqueo por Jefa
        desbloqueado = AuthenticationService.desbloquear_cuenta(
            id_personal=self.admision_user.id_personal,
            solicitante=self.jefa_user
        )
        self.assertTrue(desbloqueado.activo)
        self.assertEqual(desbloqueado.cant_intentos, 0)

        # Ahora el login con clave correcta funciona
        user, err = AuthenticationService.autenticar_personal(self.admision_user.email, 'OperadorPass123!')
        self.assertIsNotNone(user)
        self.assertIsNone(err)

    def test_autodesbloqueo_emergencia_con_token(self):
        """Admin y Jefa pueden autodesbloquearse con token criptográfico configurado en .env."""
        self.jefa_user.activo = False
        self.jefa_user.cant_intentos = 3
        self.jefa_user.save()

        token_secreto = settings.EMERGENCY_UNLOCK_SECRET_TOKEN

        # Token erróneo -> Falla
        with self.assertRaises(PermissionDenied):
            AuthenticationService.autodesbloqueo_emergencia(
                email=self.jefa_user.email,
                token_emergencia='token_falso_invalido'
            )

        # Token correcto -> Éxito
        jefa_rescatada = AuthenticationService.autodesbloqueo_emergencia(
            email=self.jefa_user.email,
            token_emergencia=token_secreto
        )
        self.assertTrue(jefa_rescatada.activo)
        self.assertEqual(jefa_rescatada.cant_intentos, 0)

        # Rol no autorizado (Admisión) no puede usar el autodesbloqueo de emergencia
        self.admision_user.activo = False
        self.admision_user.save()
        with self.assertRaises(PermissionDenied):
            AuthenticationService.autodesbloqueo_emergencia(
                email=self.admision_user.email,
                token_emergencia=token_secreto
            )

    def test_jerarquia_de_creacion_de_usuarios(self):
        """Jefa puede crear roles asistenciales pero NO roles Jefa ni Admin."""
        # Jefa creando técnico de Box -> Permitido
        datos_box = {
            'email': 'nuevo_tecnico@hospital.local',
            'nombre': 'Lucas',
            'apellidos': 'Torres',
            'dni': 35444555,
            'rol': RolPersonal.BOX,
            'password': 'Password123!'
        }
        tecnico = AuthenticationService.crear_personal(datos_box, creador=self.jefa_user)
        self.assertIsNotNone(tecnico.pk)

        # Jefa intentando crear otra Jefa -> Prohibido
        datos_otra_jefa = {
            'email': 'otra_jefa@hospital.local',
            'nombre': 'Silvia',
            'apellidos': 'Mendez',
            'dni': 24999111,
            'rol': RolPersonal.JEFA,
            'password': 'Password123!'
        }
        with self.assertRaises(PermissionDenied):
            AuthenticationService.crear_personal(datos_otra_jefa, creador=self.jefa_user)

        # Jefa intentando crear Admin -> Prohibido
        datos_admin = {
            'email': 'otro_admin@hospital.local',
            'nombre': 'Pablo',
            'apellidos': 'Castro',
            'dni': 23888222,
            'rol': RolPersonal.ADMIN,
            'password': 'Password123!'
        }
        with self.assertRaises(PermissionDenied):
            AuthenticationService.crear_personal(datos_admin, creador=self.jefa_user)

        # Admin sí puede crear rol Jefa
        jefa_por_admin = AuthenticationService.crear_personal(datos_otra_jefa, creador=self.admin_user)
        self.assertIsNotNone(jefa_por_admin.pk)

    def test_middleware_restriccion_horaria(self):
        """Personal asistencial fuera de turno es bloqueado (403), salvo habilitación extraordinaria."""
        middleware = ShiftScheduleRestrictionMiddleware(lambda req: HttpResponse("OK", status=200))

        # Configurar usuario con turno de 02:00 a 04:00 (garantizado fuera de turno a las 12:00)
        usuario_turno = Personal.objects.create_user(
            email='nocturno@hospital.local',
            password='Password123!',
            nombre='Claudio',
            apellidos='Bravo',
            dni=38123987,
            rol=RolPersonal.BOX,
            inicio_turno=time(2, 0),
            fin_turno=time(4, 0)
        )

        request = self.factory.get('/app/boxes/')
        request.user = usuario_turno

        # Si la hora actual del test está fuera de 02:00 a 04:00
        now_time = timezone.localtime(timezone.now()).time()
        if not (time(2, 0) <= now_time <= time(4, 0)):
            response = middleware(request)
            self.assertEqual(response.status_code, 403)
            self.assertIn("ACCESO_FUERA_DE_TURNO", response.content.decode('utf-8'))

            # Otorgar habilitación horaria excepcional aprobada por Jefa
            HabilitacionHoraria.objects.create(
                personal=usuario_turno,
                aprobado_por=self.jefa_user,
                fecha=timezone.localtime(timezone.now()).date(),
                hora_inicio=time(0, 0),
                hora_fin=time(23, 59),
                motivo="Cobertura guardia extra de urgencia",
                activa=True
            )

            # Ahora debe permitir el acceso
            response_habilitado = middleware(request)
            self.assertEqual(response_habilitado.status_code, 200)

    def test_dias_laborales_personal_normalizados(self):
        """Verifica la asignación normalizada (3NF) y unicidad de días de la semana."""
        from django.db import IntegrityError
        from app.models.user import DiaLaboralPersonal, DiaSemanaChoices

        # Asignar lunes (0)
        dia_lun = DiaLaboralPersonal.objects.create(
            personal=self.admision_user,
            dia_semana=DiaSemanaChoices.LUNES
        )
        self.assertEqual(dia_lun.dia_semana, 0)
        self.assertIn("Lunes", str(dia_lun))

        # Intentar duplicar Lunes para el mismo personal debe fallar por UniqueConstraint
        with self.assertRaises(IntegrityError):
            DiaLaboralPersonal.objects.create(
                personal=self.admision_user,
                dia_semana=DiaSemanaChoices.LUNES
            )

    def test_validacion_solapamiento_horario_excepcional(self):
        """Verifica que una extensión horaria no pueda solaparse con el turno regular en día laboral."""
        from django.core.exceptions import ValidationError
        from app.models.user import DiaLaboralPersonal

        hoy = timezone.localdate()
        dia_hoy_num = hoy.weekday()

        # Asignar hoy como día laboral del personal (turno 08:00 a 16:00)
        DiaLaboralPersonal.objects.get_or_create(
            personal=self.admision_user,
            dia_semana=dia_hoy_num
        )

        # 1. Extensión que colisiona (10:00 a 14:00) debe fallar en clean()
        hab_invalida = HabilitacionHoraria(
            personal=self.admision_user,
            aprobado_por=self.jefa_user,
            fecha=hoy,
            hora_inicio=time(10, 0),
            hora_fin=time(14, 0),
            motivo="Intento de extensión superpuesta"
        )
        with self.assertRaises(ValidationError):
            hab_invalida.clean()

        # 2. Extensión post-turno válida (16:00 a 20:00) debe pasar clean()
        hab_post = HabilitacionHoraria(
            personal=self.admision_user,
            aprobado_por=self.jefa_user,
            fecha=hoy,
            hora_inicio=time(16, 0),
            hora_fin=time(20, 0),
            motivo="Extensión post-turno válida"
        )
        hab_post.clean()  # No debe lanzar excepción

        # 3. Extensión pre-turno válida (06:00 a 08:00) debe pasar clean()
        hab_pre = HabilitacionHoraria(
            personal=self.admision_user,
            aprobado_por=self.jefa_user,
            fecha=hoy,
            hora_inicio=time(6, 0),
            hora_fin=time(8, 0),
            motivo="Extensión pre-turno válida"
        )
        hab_pre.clean()  # No debe lanzar excepción

    def test_bloqueo_manual_por_jefa_y_desbloqueo(self):
        """La Jefa puede bloquear manualmente a personal de admisión vía PATCH y luego desbloquearlo."""
        # 1. Bloqueo manual
        personal_bloqueado = AuthenticationService.bloquear_cuenta(
            id_personal=self.admision_user.id_personal,
            solicitante=self.jefa_user
        )
        self.assertFalse(personal_bloqueado.activo)
        self.assertEqual(personal_bloqueado.cant_intentos, 3)

        # Verificar que el usuario no puede iniciar sesión (mensaje uniforme)
        user, err = AuthenticationService.autenticar_personal(self.admision_user.email, 'OperadorPass123!')
        self.assertIsNone(user)
        self.assertEqual(err, AuthenticationService.LOGIN_UNIFORM_ERROR)

        # 2. Desbloqueo manual
        personal_desbloqueado = AuthenticationService.desbloquear_cuenta(
            id_personal=self.admision_user.id_personal,
            solicitante=self.jefa_user
        )
        self.assertTrue(personal_desbloqueado.activo)
        self.assertEqual(personal_desbloqueado.cant_intentos, 0)

        # Ahora el usuario puede autenticarse
        user, err = AuthenticationService.autenticar_personal(self.admision_user.email, 'OperadorPass123!')
        self.assertIsNotNone(user)
        self.assertIsNone(err)

    def test_bloqueo_manual_restricciones_rbac(self):
        """La Jefa no puede bloquearse a sí misma ni a un Admin."""
        # Autobloqueo
        with self.assertRaises(PermissionDenied):
            AuthenticationService.bloquear_cuenta(
                id_personal=self.jefa_user.id_personal,
                solicitante=self.jefa_user
            )

        # Bloquear a un Admin
        with self.assertRaises(PermissionDenied):
            AuthenticationService.bloquear_cuenta(
                id_personal=self.admin_user.id_personal,
                solicitante=self.jefa_user
            )


    def test_endpoint_crear_personal_retorna_201_y_serializa_instancia(self):
        """Verifica que POST /app/users/ asigne serializer.instance y retorne 201 sin AttributeError."""
        from rest_framework.test import APIClient
        client = APIClient()
        client.force_authenticate(user=self.jefa_user)

        payload = {
            'email': 'nuevo_api_box@hospital.local',
            'password': 'Password123!',
            'nombre': 'Camila',
            'apellidos': 'Romero',
            'dni': 39888777,
            'rol': RolPersonal.BOX,
            'inicio_turno': '08:00:00',
            'fin_turno': '16:00:00',
            'dias_laborales': [0, 1, 2, 3, 4],
        }
        res = client.post('/app/users/', payload, format='json')
        self.assertEqual(res.status_code, 201)
        self.assertEqual(res.data['email'], 'nuevo_api_box@hospital.local')
        self.assertEqual(res.data['dias_laborales_detalle'], [0, 1, 2, 3, 4])

    def test_middleware_turno_nocturno_cruce_medianoche_y_exempt_paths(self):
        """Valida cruce de medianoche en turnos nocturnos y limpieza de EXEMPT_PATHS."""
        middleware = ShiftScheduleRestrictionMiddleware(lambda req: HttpResponse("OK", status=200))

        # Schema/docs ya no están exentos; rutas de tótem y csrf siguen exentas
        self.assertNotIn('/api/schema/', middleware.EXEMPT_PATHS)
        self.assertNotIn('/api/docs/', middleware.EXEMPT_PATHS)
        for ruta in (
            '/app/turnos-recepcion/totem/',
            '/app/monitores/totem/desbloquear/',
            '/app/monitores/totem/estado-acceso/',
            '/app/auth/csrf/',
        ):
            self.assertIn(ruta, middleware.EXEMPT_PATHS)

        tecnico_nocturno = Personal.objects.create_user(
            email='guardia_noche@hospital.local',
            password='Password123!',
            nombre='Diego',
            apellidos='Paz',
            dni=39555666,
            rol=RolPersonal.BOX,
            inicio_turno=time(22, 0),
            fin_turno=time(6, 0),
        )
        # Trabaja únicamente viernes (weekday=4)
        DiaLaboralPersonal.objects.create(personal=tecnico_nocturno, dia_semana=4)

        tz = timezone.get_current_timezone()
        # Sábado 02:00 (continuación del turno del viernes 22:00->06:00) -> Permitido
        sabado_2am = timezone.make_aware(datetime(2026, 11, 28, 2, 0), tz)
        with patch('app.middlewares.security.timezone.now', return_value=sabado_2am):
            req_sab = self.factory.get('/app/boxes/')
            req_sab.user = tecnico_nocturno
            resp_sab = middleware(req_sab)
            self.assertEqual(resp_sab.status_code, 200)

        # Domingo 02:00 (sábado NO era día laboral) -> Bloqueado 403
        domingo_2am = timezone.make_aware(datetime(2026, 11, 29, 2, 0), tz)
        with patch('app.middlewares.security.timezone.now', return_value=domingo_2am):
            req_dom = self.factory.get('/app/boxes/')
            req_dom.user = tecnico_nocturno
            resp_dom = middleware(req_dom)
            self.assertEqual(resp_dom.status_code, 403)

            # Con HabilitacionHoraria nocturna activa iniciada el sábado -> Permitido
            HabilitacionHoraria.objects.create(
                personal=tecnico_nocturno,
                aprobado_por=self.jefa_user,
                fecha=domingo_2am.date() - timedelta(days=1),
                hora_inicio=time(22, 0),
                hora_fin=time(6, 0),
                motivo='Guardia nocturna excepcional',
                activa=True,
            )
            resp_dom_hab = middleware(req_dom)
            self.assertEqual(resp_dom_hab.status_code, 200)
