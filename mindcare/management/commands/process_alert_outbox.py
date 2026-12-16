import logging
import os
import time

from django.core.management.base import BaseCommand, CommandError
from django.db import close_old_connections

from mindcare.notifications.outbox_service import process_outbox_batch


logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = 'Process queued AlertOutbox notifications (SMS, Moderator In-App, Email) asynchronously.'

    def add_arguments(self, parser):
        parser.add_argument('--once', action='store_true', help='Drain currently due outbox entries, then exit.')
        parser.add_argument('--poll-interval', type=float, default=2.0)

    def handle(self, *args, **options):
        interval = options['poll_interval']
        if not 0.1 <= interval <= 60.0:
            raise CommandError('poll-interval must be between 0.1 and 60 seconds.')
        worker_id = f'outbox-worker-{os.getpid()}'
        self.stdout.write(f'AlertOutbox worker ready. worker_id={worker_id}')
        try:
            while True:
                close_old_connections()
                counts = process_outbox_batch(limit=25, worker_id=worker_id)
                if options['once'] and not counts:
                    break
                if not counts:
                    time.sleep(interval)
        except KeyboardInterrupt:
            self.stdout.write('AlertOutbox worker stopped.')
