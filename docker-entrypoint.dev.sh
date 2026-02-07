#!/bin/bash
set -e

# Run migrations
python manage.py migrate --noinput

# Create superuser if it doesn't exist
python manage.py shell << 'EOF'
from django.contrib.auth import get_user_model
import secrets
import string

User = get_user_model()

if not User.objects.filter(is_superuser=True).exists():
    password = ''.join(secrets.choice(string.ascii_letters + string.digits) for _ in range(16))
    User.objects.create_superuser(
        username='admin',
        email='admin@localhost',
        password=password
    )
    print(f"\n{'='*60}")
    print("SUPERUSER CREATED")
    print(f"Username: admin")
    print(f"Password: {password}")
    print("Please change this password after first login!")
    print(f"{'='*60}\n")
else:
    print("Superuser already exists, skipping creation.")
EOF

# Start the server
exec uvicorn nexopia.asgi:application --host 0.0.0.0 --port 8080
