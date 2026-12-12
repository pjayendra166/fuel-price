#!/bin/sh
# Container entrypoint: prepare the database, then hand the process over to gunicorn.
set -e

python manage.py migrate --noinput
python manage.py load_fuel_stations

# exec: gunicorn becomes PID 1 and receives Docker's SIGTERM for a graceful shutdown.
# WEB_CONCURRENCY sets the number of workers (gunicorn reads it itself).
exec gunicorn config.wsgi:application \
    --bind "0.0.0.0:${PORT:-8000}" \
    --timeout 60 \
    --graceful-timeout 30 \
    --access-logfile -
