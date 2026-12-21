"""Runtime settings for the Coolify web container."""

import os

bind = f"0.0.0.0:{os.getenv('PORT', '8000')}"
workers = int(os.getenv('WEB_CONCURRENCY', '2'))
worker_class = 'gthread'
threads = int(os.getenv('GUNICORN_THREADS', '4'))
# Remote AI requests can take up to 300 seconds.
timeout = int(os.getenv('GUNICORN_TIMEOUT', '360'))
graceful_timeout = int(os.getenv('GUNICORN_GRACEFUL_TIMEOUT', '360'))
accesslog = '-'
errorlog = '-'
capture_output = True
