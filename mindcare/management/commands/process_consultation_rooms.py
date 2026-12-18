import time

from django.core.management.base import BaseCommand, CommandError
from django.db import OperationalError, close_old_connections

from mindcare.integrations.livekit import consultation_livekit_configured
from mindcare.services.consultation import close_due_rooms


class Command(BaseCommand):
    help = 'Close ended consultation rooms and retry temporary LiveKit failures.'

    def add_arguments(self, parser):
        parser.add_argument('--once', action='store_true')

    def handle(self, *args, **options):
        if not consultation_livekit_configured():
            raise CommandError('Consultation LiveKit is not configured.')
        while True:
            close_old_connections()
            try:
                close_due_rooms()
            except OperationalError as error:
                # Local SQLite can briefly be busy while a token request provisions a room.
                if 'lock' not in str(error).lower() or options['once']:
                    raise
            if options['once']:
                return
            time.sleep(2)
