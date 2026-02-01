import multiprocessing

from django.core.wsgi import get_wsgi_application
from uvicorn_worker import UvicornWorker as BaseUvicornWorker


class UvicornWorker(BaseUvicornWorker):
    CONFIG_KWARGS = {"loop": "uvloop", "http": "httptools", "lifespan": "off"}


def wsgi_fallback_app(environ, start_response):
    wsgi_application = get_wsgi_application()
    return wsgi_application(environ, start_response)


workers = multiprocessing.cpu_count() + 1
threads = 2
worker_class = UvicornWorker
preload_app = True

bind = "unix:/var/run/uvicorn/uvicorn.sock"
umask = 0
backlog = 512

timeout = 60
keepalive = 15
graceful_timeout = 20

max_requests = 5000
max_requests_jitter = 100
forwarded_allow_ips = "*"

limit_request_line = 8190
limit_request_fields = 100
limit_request_field_size = 8190

accesslog = "-"
errorlog = "-"
loglevel = "info"
