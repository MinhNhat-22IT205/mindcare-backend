"""Isolated browser-test settings; never use for deployment.

DATABASE_URL='' ../venv/bin/python manage.py migrate --settings=mindcare.tests.chat_e2e_settings
DATABASE_URL='' ../venv/bin/python manage.py runserver 127.0.0.1:8137 --settings=mindcare.tests.chat_e2e_settings --noreload
"""
import tempfile
from pathlib import Path
from config.settings import *  # noqa: F403

DATABASES = {'default': {'ENGINE': 'django.db.backends.sqlite3',
                         'NAME': str(Path(tempfile.gettempdir()) / 'mindcare-chat-e2e.sqlite3')}}
ALLOWED_HOSTS = ['localhost', '127.0.0.1', 'testserver']
MINDCARE_DATA_ENCRYPTION_KEY = 'MDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDA='
MINDCARE_CHAT_RESPONDER = 'mindcare.tests.chat_e2e_settings.respond'
MINDCARE_ESCONV_TIMEOUT_SECONDS = 120
MINDCARE_CHAT_ANALYSIS_ENQUEUE = ''
MINDCARE_SAFETY_DETECTOR = 'mindcare.services.chat_safety.detect_safety'
MINDCARE_CHAT_OUTPUT_GUARD = 'mindcare.services.chat_safety.guard_output'


def respond(payload):
    import time
    time.sleep(0.3)
    return {'stage': 'comforting', 'strategy': 'reflection_of_feelings',
            'response': 'Mình hiểu bạn đang mệt. Mình sẵn sàng lắng nghe bạn.'}
