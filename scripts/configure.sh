#!/bin/sh
echo "Starting configuration process..."
supervisorctl -c /etc/supervisor/conf.d/supervisord.conf update
echo "Starting uvicorn..."
supervisorctl -c /etc/supervisor/conf.d/supervisord.conf start uvicorn
echo "Waiting for socket file to be created..."
ATTEMPTS=0
MAX_ATTEMPTS=30
while [ ! -S /var/run/uvicorn/uvicorn.sock ] && [ $ATTEMPTS -lt $MAX_ATTEMPTS ]; do
    ATTEMPTS=$((ATTEMPTS+1))
    echo "Attempt $ATTEMPTS: Socket not found, waiting..."
    sleep 1
done

if [ -S /var/run/uvicorn/uvicorn.sock ]; then
    echo "Socket file found! Application should be available now."
else
    echo "Socket file not created after $MAX_ATTEMPTS attempts. Check uvicorn logs for errors."
fi

supervisorctl -c /etc/supervisor/conf.d/supervisord.conf start nginx
