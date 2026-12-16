#!/usr/bin/env bash
# Render Free has no separate worker/cron service, so the single web service
# runs three processes: the AI report worker and the alert-outbox worker in
# the background, Gunicorn in the foreground. They sleep and wake together;
# work queued while the service is awake is picked up within one poll
# interval, and anything left queued is picked up on the next boot.
#
# Migrations run first, before any process serves traffic: Render Free has
# no shell or one-off job, and booting new code against an unmigrated schema
# would fail requests silently. `migrate` is a no-op when the schema is
# current, so the cost is a few seconds of cold start. A bounded retry covers
# Neon waking up; if the database is still unreachable the service exits
# loudly instead of serving on a stale schema.
#
# Each worker is supervised with capped backoff rather than left dead or
# restarted in a tight loop: a transient database error should not silently
# disable reports or alerts until the next deploy, while a persistent
# configuration error (for example a missing OPENROUTER_API_KEY) stays
# visible in the logs at most once a minute and never takes the web process
# down with it. Nothing pings the service to keep it awake.
set -u

cd "$(dirname "$0")/.." || exit 1

attempt=1
until python manage.py migrate --noinput; do
    if [ "$attempt" -ge 4 ]; then
        echo "migrate failed after $attempt attempts; not starting on an unmigrated schema" >&2
        exit 1
    fi
    delay=$(( attempt * 5 ))
    echo "migrate attempt $attempt failed; retrying in ${delay}s" >&2
    attempt=$(( attempt + 1 ))
    sleep "$delay"
done

report_pid=""
outbox_pid=""
web_pid=""

# run_worker <log label> <management command> [args...]
run_worker() {
    label="$1"
    shift
    child=""
    trap 'if [ -n "$child" ]; then kill -TERM "$child" 2>/dev/null; fi; exit 0' TERM INT
    backoff=5
    while true; do
        started_at=$(date +%s)
        python -u manage.py "$@" &
        child=$!
        wait "$child"
        status=$?
        child=""
        # A worker that ran healthily for a while earns a fresh backoff.
        if [ $(( $(date +%s) - started_at )) -ge 120 ]; then
            backoff=5
        fi
        echo "$label exited status=$status; restarting in ${backoff}s" >&2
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
    for pid in "$web_pid" "$report_pid" "$outbox_pid"; do
        if [ -n "$pid" ]; then
            kill -TERM "$pid" 2>/dev/null
        fi
    done
    for pid in "$web_pid" "$report_pid" "$outbox_pid"; do
        if [ -n "$pid" ]; then
            wait "$pid" 2>/dev/null
        fi
    done
    exit 0
}
trap shutdown TERM INT

# Start the workers first, in the background, so they can never delay
# Gunicorn binding $PORT for Render's port detection. Poll intervals stay at
# 5s or more to spare the free 0.1 CPU and Neon.
run_worker "AI report worker" process_analysis_jobs --poll-interval 5 &
report_pid=$!
run_worker "Alert outbox worker" process_alert_outbox --poll-interval 5 &
outbox_pid=$!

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
# The web process is the service: if it exits, take the workers with it.
kill -TERM "$report_pid" "$outbox_pid" 2>/dev/null
wait "$report_pid" 2>/dev/null
wait "$outbox_pid" 2>/dev/null
exit "$status"
