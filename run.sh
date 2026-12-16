#!/bin/bash

docker run -p 8080:8080 \
-e DATABASE_URL="${DATABASE_URL:?Set DATABASE_URL}" \
-e SECRET_KEY="${SECRET_KEY:-your-secret-key}" \
-e DEBUG="${DEBUG:-true}" \
nexopia-dev
