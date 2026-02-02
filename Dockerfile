FROM alpine:3.22 AS builder

ARG ARCH=x86_64
ENV PYTHONDONTWRITEBYTECODE=1 \
	PYTHONUNBUFFERED=1 \
	PYTHONHASHSEED=random \
	PIP_NO_CACHE_DIR=off \
	PIP_DISABLE_PIP_VERSION_CHECK=on \
	CRYPTOGRAPHY_DONT_BUILD_RUST=1 \
	PATH=/app/venv/bin:${PATH} \
	VIRTUAL_ENV=/app/venv

WORKDIR /app

RUN apk add --no-cache --update \
	python3 python3-dev build-base postgresql-dev \
	libffi-dev jpeg-dev zlib-dev openssl ca-certificates \
	py3-pip wget nginx libstdc++ \
    && mkdir /app/static \
	&& python -m venv /app/venv \
	&& /app/venv/bin/python -m ensurepip \
	&& rm -rf /usr/lib/python*/ensurepip \
	&& rm -rf /root/.cache \
	&& rm -rf /var/cache/apk/*

COPY nexopia/static /app/static

# Install Node.js and npm for Tailwind/Alpine build
COPY package.json package-lock.json postcss.config.js tailwind.config.js ./
RUN apk add --no-cache nodejs npm \
    && npm install && npx tailwindcss -i /app/static/css/main.css -o /app/static/css/tailwind.css --minify \
    && cp node_modules/alpinejs/dist/cdn.min.js /app/static/js/alpine.js

FROM alpine:3.22

COPY --from=builder /app/venv /app/venv
COPY --from=builder /usr/sbin/nginx /usr/sbin/nginx
COPY --from=builder /etc/nginx /etc/nginx
COPY --from=builder /usr/lib/nginx /usr/lib/nginx
COPY --from=builder /app/static/css/tailwind.css /app/static/css/tailwind.css
COPY --from=builder /app/static/js/alpine.js /app/static/js/alpine.js

WORKDIR /app

RUN apk add --no-cache \
    python3 supervisor postgresql-client bash pcre2 libstdc++ \
    && rm -rf /var/cache/apk/* \
    && rm -f /etc/logrotate.d/* \
	&& touch /var/log/messages \
	&& mkdir -p /var/log/supervisor/conf.d \
	&& ldconfig /usr/local/lib

COPY conf/etc /etc/

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONHASHSEED=random \
    PIP_NO_CACHE_DIR=off \
    PIP_DISABLE_PIP_VERSION_CHECK=on \
    CRYPTOGRAPHY_DONT_BUILD_RUST=1 \
    DJANGO_SETTINGS_MODULE=nexopia.settings \
    PYTHONPATH=/app \
    PATH=/venv/bin:${PATH} \
    VIRTUAL_ENV=/venv \
    UV_PROJECT_ENVIRONMENT=/venv \
    UV_COMPILE_BYTECODE=1 \
    COVERAGE_CORE=sysmon

COPY conf/etc /etc/
COPY pyproject.toml uv.lock gunicorn.conf.py /app/
COPY nexopia /app
COPY scripts /app/scripts

COPY robots.txt /app/static/

RUN apk add --no-cache --virtual .build-deps \
         gcc \
         python3-dev \
         musl-dev \
         linux-headers \
	&& /app/venv/bin/pip install --no-cache-dir --upgrade pip uv \
	&& python -m venv /venv && /venv/bin/pip install --no-cache-dir uv && /venv/bin/python -m uv sync --frozen --no-install-project \
	&& chmod +x /app/scripts/* \
    && apk del .build-deps \
	&& adduser -D -g 'Nginx user' nginx \
	&& mkdir -p /etc/nginx/sites-enabled /var/log/nginx /run/nginx /var/log/supervisor \
	&& mkdir -p /var/run/uvicorn \
	&& chown nginx:nginx /var/run/uvicorn \
    && chown -R nginx:nginx /usr/lib/nginx /var/log/nginx \
    && mkdir -p /var/lib/nginx/logs /var/lib/nginx/tmp/client_body \
    && chown -R nginx:nginx /var/lib/nginx \
    && ln -s /etc/nginx/sites-available/app.conf /etc/nginx/sites-enabled/app.conf \
    && touch /var/log/supervisor/application.log \
    && chmod 666 /var/log/supervisor/application.log \
    && /venv/bin/python /app/manage.py collectstatic --noinput

VOLUME ["/var/log/supervisor"]

CMD ["/usr/bin/supervisord", "-c", "/etc/supervisor/conf.d/supervisord.conf"]
