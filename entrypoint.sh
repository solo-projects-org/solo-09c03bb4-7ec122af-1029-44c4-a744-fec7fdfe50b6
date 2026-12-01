#!/bin/sh
# Initialise schema (idempotent), seed demo data only when the database
# is empty, then serve the app.
set -e

python -m app.cli init-db
python -m app.cli seed-demo || true

exec gunicorn --bind 0.0.0.0:8000 --workers 1 --threads 8 --timeout 60 'app:create_app()'
