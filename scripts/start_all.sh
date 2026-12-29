#!/bin/bash
# Runs the web app and the background worker (with its scheduler) in one
# container, for hosts that limit the number of services. If either stops, the
# container exits so the host restarts both. Keep this at one replica.
celery -A workers.celery_tasks.celery_app worker -B --loglevel=info --concurrency 1 -s /tmp/celerybeat &
worker=$!
uvicorn api.main:app --host 0.0.0.0 --port "${PORT:-8000}" &
web=$!

stopping=0
trap 'stopping=1; kill -TERM "$worker" "$web" 2>/dev/null' TERM INT

wait -n "$worker" "$web"
code=$?
kill -TERM "$worker" "$web" 2>/dev/null
wait "$worker" "$web"

[ "$stopping" = 1 ] && exit 0
# A clean exit of one half is still a failure for the whole app.
[ "$code" = 0 ] && code=1
exit "$code"
