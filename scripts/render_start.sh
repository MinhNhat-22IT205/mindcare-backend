#!/usr/bin/env bash
# Render Free has no separate worker/cron service, so the single web service
# runs both processes: the AI report worker in the background and Gunicorn in
# the foreground. They sleep and wake together; a report queued while the
# service is awake is picked up within one poll interval, and a job left
# queued from an earlier run is picked up on the next boot.
#
# The worker is supervised with capped backoff rather than left dead or
# restarted in a tight loop: a transient database error should not silently
# disable reports until the next deploy, while a persistent configuration
# error (for example a missing OPENROUTER_API_KEY) stays visible in the logs
# at most once a minute and never takes the web process down with it.
# No migrations run here and nothing pings the service to keep it awake.
set -u

cd "$(dirname "$0")/.." || exit 1

worker_pid=""
web_pid=""

run_worker() {
    child=""
    trap 'if [ -n "$child" ]; then kill -TERM "$child" 2>/dev/null; fi; exit 0' TERM INT
    backoff=5
    while true; do
        started_at=$(date +%s)
        python -u manage.py process_analysis_jobs --poll-interval 5 &
        child=$!
        wait "$child"
        status=$?
        child=""
        # A worker that ran healthily for a while earns a fresh backoff.
        if [ $(( $(date +%s) - started_at )) -ge 120 ]; then
            backoff=5
        fi
        echo "AI report worker exited status=$status; restarting in ${backoff}s" >&2
        sleep "$backoff" &
        child=$!
        wait "$child"
        child=""
        backoff=$(( backoff * 2 ))
        if [ "$backoff" -gt 60 ]; then
            backoff=60
        fi
    done
}

shutdown() {
    trap - TERM INT
    if [ -n "$web_pid" ]; then
        kill -TERM "$web_pid" 2>/dev/null
    fi
    if [ -n "$worker_pid" ]; then
        kill -TERM "$worker_pid" 2>/dev/null
    fi
    if [ -n "$web_pid" ]; then
        wait "$web_pid" 2>/dev/null
    fi
    if [ -n "$worker_pid" ]; then
        wait "$worker_pid" 2>/dev/null
    fi
    exit 0
}
trap shutdown TERM INT

# Start the worker first, in the background, so it can never delay Gunicorn
# binding $PORT for Render's port detection.
run_worker &
worker_pid=$!

# 1 Gunicorn worker: rate limiting uses the in-process cache. Timeout must
# exceed the 300s synchronous Modal chat call.
gunicorn config.wsgi:application \
    --bind "0.0.0.0:${PORT:-8000}" \
    --workers 1 --threads 4 \
    --timeout 360 --graceful-timeout 30 --keep-alive 5 \
    --access-logfile - --error-logfile - &
web_pid=$!

wait "$web_pid"
status=$?
# The web process is the service: if it exits, take the worker with it.
kill -TERM "$worker_pid" 2>/dev/null
wait "$worker_pid" 2>/dev/null
exit "$status"
