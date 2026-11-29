import os
from django.core.asgi import get_asgi_application
from django.conf import settings

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'my_project.settings.base')

django_asgi_app = get_asgi_application()

from channels.routing import ProtocolTypeRouter, URLRouter
from channels.security.websocket import OriginValidator
from channels.auth import AuthMiddlewareStack
from app.routing import websocket_urlpatterns
from app.middlewares.ws_auth import QueryStringAuthMiddleware

# Lista explícita de orígenes exactos permitidos para WebSockets (sin comodines .vercel.app)
_raw_ws_origins = getattr(settings, 'ALLOWED_WS_ORIGINS', None)
if not _raw_ws_origins:
    _env_ws = os.environ.get('ALLOWED_WS_ORIGINS', '')
    _raw_ws_origins = (
        [o.strip() for o in _env_ws.split(',') if o.strip()]
        if _env_ws
        else list(getattr(settings, 'CORS_ALLOWED_ORIGINS', []))
    )

ALLOWED_WS_ORIGINS = [
    origin.strip()
    for origin in _raw_ws_origins
    if origin and origin.strip() and origin.strip() not in ('.vercel.app', 'https://.vercel.app', '*.vercel.app')
]


application = ProtocolTypeRouter({
    "http": django_asgi_app,
    "websocket": OriginValidator(
        AuthMiddlewareStack(
            QueryStringAuthMiddleware(
                URLRouter(websocket_urlpatterns)
            )
        ),
        allowed_origins=ALLOWED_WS_ORIGINS
    ),
})


app = application
