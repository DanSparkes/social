.EXPORT_ALL_VARIABLES:
start:
	docker-compose up -d

stop:
	docker-compose down

rebuild:
	docker-compose build --no-cache

restart:
	make stop
	make start

shell:
	docker-compose exec api sh -c "python manage.py shell_plus"

bash:
	docker-compose exec api bash

logs:
	docker-compose logs -f api


IMAGE := nexoregistry.azurecr.io/nexopia-web:dev

.PHONY: remote-docker-dev

remote-docker-dev:
	docker build --no-cache -f Dockerfile.dev -t $(IMAGE) .
	docker push $(IMAGE)
