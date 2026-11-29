import base64

from django.conf import settings
from django.core.cache import cache
from django.test import TestCase
from rest_framework import status
from rest_framework.test import APIClient

from app.models.user import Personal, RolPersonal


class TestCorsCsrfAndSessionSecurity(TestCase):
    def setUp(self):
        cache.clear()
        self.user = Personal.objects.create_user(
            email='csrf.user@hospital.local',
            password='Password123!',
            nombre='Carlos',
            apellidos='Perez',
            dni='23000001',
            rol=RolPersonal.JEFA,
            activo=True,
        )

    def test_samesite_lax_and_no_csrf_exempt_auth(self):
        self.assertEqual(settings.SESSION_COOKIE_SAMESITE, 'Lax')
        self.assertEqual(settings.CSRF_COOKIE_SAMESITE, 'Lax')
        self.assertEqual(
            settings.REST_FRAMEWORK['DEFAULT_AUTHENTICATION_CLASSES'],
            ['rest_framework.authentication.SessionAuthentication'],
        )

    def test_csrf_bootstrap_and_enforced_csrf_on_mutations(self):
        client = APIClient(enforce_csrf_checks=True)

        # GET /app/auth/csrf/ entrega cookie csrftoken
        csrf_resp = client.get('/app/auth/csrf/')
        self.assertEqual(csrf_resp.status_code, status.HTTP_200_OK)
        self.assertIn('csrftoken', csrf_resp.cookies)
        csrf_token = csrf_resp.cookies['csrftoken'].value
        self.assertTrue(csrf_token)

        # Login sin X-CSRFToken cuando hay cookie CSRF -> 403 por CSRF
        no_csrf_login = client.post(
            '/app/auth/login/',
            {'email': self.user.email, 'password': 'Password123!'},
            format='json',
        )
        self.assertEqual(no_csrf_login.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(no_csrf_login.json().get('error'), 'CSRF_VALIDATION_FAILED')

        # Login con X-CSRFToken -> 200
        ok_login = client.post(
            '/app/auth/login/',
            {'email': self.user.email, 'password': 'Password123!'},
            format='json',
            HTTP_X_CSRFTOKEN=csrf_token,
        )
        self.assertEqual(ok_login.status_code, status.HTTP_200_OK)

        # Releer csrftoken rotado tras login()
        active_csrf = client.cookies['csrftoken'].value

        # POST /app/auth/ws-ticket/ sin X-CSRFToken -> 403 por CSRF
        ws_no_csrf = client.post('/app/auth/ws-ticket/', {}, format='json')
        self.assertEqual(ws_no_csrf.status_code, status.HTTP_403_FORBIDDEN)
        self.assertIn('CSRF', str(ws_no_csrf.data))

        # POST /app/auth/ws-ticket/ con X-CSRFToken -> 200 {ticket, expires_in}
        ws_ok = client.post(
            '/app/auth/ws-ticket/',
            {},
            format='json',
            HTTP_X_CSRFTOKEN=active_csrf,
        )
        self.assertEqual(ws_ok.status_code, status.HTTP_200_OK)
        self.assertIn('ticket', ws_ok.data)
        self.assertEqual(ws_ok.data['expires_in'], 30)

    def test_basic_authentication_rejected(self):
        client = APIClient()
        creds = base64.b64encode(f'{self.user.email}:Password123!'.encode()).decode()
        resp = client.get('/app/auth/session/', HTTP_AUTHORIZATION=f'Basic {creds}')
        self.assertIn(resp.status_code, (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN))

    def test_cors_rejects_arbitrary_vercel_and_allows_explicit_origin(self):
        client = APIClient()
        evil_resp = client.options(
            '/app/auth/csrf/',
            HTTP_ORIGIN='https://evil-app-123.vercel.app',
            HTTP_ACCESS_CONTROL_REQUEST_METHOD='GET',
        )
        self.assertNotIn('Access-Control-Allow-Origin', evil_resp.headers)

        ok_resp = client.options(
            '/app/auth/csrf/',
            HTTP_ORIGIN='http://localhost:5173',
            HTTP_ACCESS_CONTROL_REQUEST_METHOD='GET',
        )
        self.assertEqual(ok_resp.headers.get('Access-Control-Allow-Origin'), 'http://localhost:5173')

    def test_allowed_hosts_rejects_wildcard_vercel_host(self):
        client = APIClient()
        resp = client.get('/app/auth/csrf/', HTTP_HOST='malicious.vercel.app')
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
