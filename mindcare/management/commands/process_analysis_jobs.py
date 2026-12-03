import logging
import os
import time

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import close_old_connections

from mindcare.models import AnalysisRun
from mindcare.services.analysis_jobs import fail_abandoned_runs, validate_configuration
from mindcare.services.analysis_errors import ReportAnalysisError
from mindcare.services.deep_analysis import DeepAnalysisService


logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = 'Process persisted AI report jobs. Run alongside the Django web server.'

    def add_arguments(self, parser):
        parser.add_argument('--once', action='store_true', help='Drain currently queued jobs, then exit.')
        parser.add_argument('--poll-interval', type=float, default=2)

    def handle(self, *args, **options):
        if not 0.1 <= options['poll_interval'] <= 60:
            raise CommandError('poll-interval must be between 0.1 and 60 seconds.')
        try:
            validate_configuration()
        except ReportAnalysisError as error:
            raise CommandError(error.code) from None
        self.stdout.write('AI report worker ready. pid=%s model=%s' % (
            os.getpid(), settings.OPENROUTER_REPORT_MODEL or 'auto-free-text'))
        try:
            while True:
                close_old_connections()
                fail_abandoned_runs()
                ids = list(AnalysisRun.objects.filter(analysis_type='deep', status='queued')
                           .order_by('created_at', 'id').values_list('id', flat=True)[:20])
                for run_id in ids:
                    try:
                        DeepAnalysisService.run_for_queued(run_id)
                    except Exception as error:
                        # Status contains a safe public code. Never log private exceptions.
                        failed = AnalysisRun.objects.filter(id=run_id).values('data_quality').first()
                        code = (failed or {}).get('data_quality', {}).get('failure_code', 'ANALYSIS_FAILED')
                        logger.warning('AI report job failed run_id=%s code=%s model=%s error_type=%s',
                                       run_id, code, settings.OPENROUTER_REPORT_MODEL or 'auto-free-text',
                                       type(error).__name__)
                if options['once'] and not ids:
                    break
                if not ids:
                    time.sleep(options['poll_interval'])
        except KeyboardInterrupt:
            self.stdout.write('AI report worker stopped.')
