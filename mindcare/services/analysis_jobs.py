"""The AnalysisRun table is a durable queue consumed by process_analysis_jobs."""
from datetime import timedelta

from django.conf import settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from mindcare.models import AnalysisRun


def validate_configuration():
    if settings.MINDCARE_DEEP_ANALYZER == 'mindcare.integrations.openrouter_reports.analyze':
        from mindcare.integrations.openrouter_reports import validate_configuration as validate_provider
        validate_provider()


def enqueue(run_id):
    validate_configuration()
    # The committed row IS the queue. A worker can already have claimed or
    # finished it before this on-commit callback runs; those states are valid.
    if not AnalysisRun.objects.filter(id=run_id, analysis_type='deep').exists():
        raise ValueError('Expected a persisted analysis run.')


def fail_abandoned_runs():
    """A crashed worker must not leave a run blocking all future requests forever."""
    cutoff = timezone.now() - timedelta(minutes=10)
    for run in AnalysisRun.objects.filter(analysis_type='deep', status='running'):
        started = parse_datetime(str(run.data_quality.get('started_at', '')))
        if (started or run.created_at) < cutoff:
            AnalysisRun.objects.filter(id=run.id, status='running', data_quality=run.data_quality).update(
                status='failed', completed_at=timezone.now(), data_quality={'failure_code': 'REPORT_TIMEOUT'})
