import os
import re

from django.core.asgi import get_asgi_application
from django.core.wsgi import get_wsgi_application

WSGI_URL_PATTERNS = [
    r"^/health",
]

# Compile the patterns for faster matching
WSGI_URL_PATTERNS_COMPILED = [re.compile(pattern) for pattern in WSGI_URL_PATTERNS]


class ASGIWithWSGIFallbackApplication:
    """
    Custom ASGI application that routes specific paths to WSGI
    """

    def __init__(self):
        os.environ.setdefault("DJANGO_SETTINGS_MODULE", "nexopia.settings")
        self.asgi_app = get_asgi_application()
        self.wsgi_app = get_wsgi_application()

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.asgi_app(scope, receive, send)
            return

        path = scope.get("path", "")

        if any(pattern.match(path) for pattern in WSGI_URL_PATTERNS_COMPILED):
            if "server" not in scope or scope["server"] is None:
                scope["server"] = ("localhost", 8000)
            await self.call_wsgi(scope, receive, send)
        else:
            await self.asgi_app(scope, receive, send)

    async def call_wsgi(self, scope, receive, send):
        """
        Bridge from ASGI to WSGI
        """
        from asgiref.wsgi import WsgiToAsgi

        wsgi_to_asgi = WsgiToAsgi(self.wsgi_app)
        await wsgi_to_asgi(scope, receive, send)


application = ASGIWithWSGIFallbackApplication()
