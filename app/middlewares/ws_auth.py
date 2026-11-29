# app/middlewares/ws_auth.py
from channels.db import database_sync_to_async
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.contrib.sessions.models import Session
from django.db import close_old_connections, connection
from django.utils import timezone

User = get_user_model()


@database_sync_to_async
def get_user_from_session(session_key):
    close_old_connections()
    try:
        if not session_key:
            return AnonymousUser()
        session = Session.objects.get(
            session_key=session_key,
            expire_date__gt=timezone.now(),
        )
        user_id = session.get_decoded().get('_auth_user_id')
        if not user_id:
            return AnonymousUser()
        return User.objects.get(pk=user_id, activo=True)
    except Exception:
        return AnonymousUser()
    finally:
        connection.close()


class QueryStringAuthMiddleware:
    """
    Middleware WebSocket endurecido:
    - Elimina por completo la autenticación vía query string (?token= / ?sessionid=).
    - Valida cualquier cookie de sesión contra expire_date__gt=timezone.now() y user.activo.
    """

    def __init__(self, inner):
        self.inner = inner

    async def __call__(self, scope, receive, send):
        scope = dict(scope)
        cookies = scope.get('cookies') or {}
        cookie_name = getattr(settings, 'SESSION_COOKIE_NAME', 'sessionid')
        session_key = cookies.get(cookie_name)

        if session_key:
            scope['user'] = await get_user_from_session(session_key)
        else:
            existing_user = scope.get('user')
            if existing_user and getattr(existing_user, 'is_authenticated', False):
                if not getattr(existing_user, 'activo', False):
                    scope['user'] = AnonymousUser()

        return await self.inner(scope, receive, send)
