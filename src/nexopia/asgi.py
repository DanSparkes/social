"""
ASGI config for nexopia project.

It exposes the ASGI callable as a module-level variable named ``application``.

For more information on this file, see
https://docs.djangoproject.com/en/6.0/howto/deployment/asgi/
"""

import os

from nexopia.routing import ASGIWithWSGIFallbackApplication

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "nexopia.settings")

application = ASGIWithWSGIFallbackApplication()
