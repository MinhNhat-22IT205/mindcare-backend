import uuid

from django.core.management.base import BaseCommand, CommandError

from mindcare.notifications.sms_providers import SMSRequest, SandboxSMSProvider
from mindcare.notifications.twilio_provider import TwilioSMSProvider


class Command(BaseCommand):
    help = 'Send an explicit synthetic SMS in Sandbox or Twilio Trial.'

    def add_arguments(self, parser):
        parser.add_argument('--provider', required=True, choices=('sandbox', 'twilio'))
        parser.add_argument('--to', help='Synthetic sandbox destination or verified and allowlisted Twilio Trial number.')
        parser.add_argument('--scenario', choices=('success', 'failure', 'retry', 'timeout'), default='success')

    def handle(self, *args, **options):
        trial = options['provider'] == 'twilio'
        if trial and (not options['to'] or options['scenario'] != 'success'):
            raise CommandError('Twilio Trial requires --to and only supports the success scenario.')
        provider = TwilioSMSProvider() if trial else SandboxSMSProvider(scenario=options['scenario'])
        result = provider.send(SMSRequest(
            to_phone=options['to'] or '+12025550100', message='', idempotency_key=f'demo:{uuid.uuid4()}',
            delivery_mode='TWILIO_TRIAL' if trial else 'SANDBOX', purpose='trial_demo',
        ))
        if result.provider_message_id:
            self.stdout.write(f'SID={result.provider_message_id} provider_status={result.provider_status} status={result.outcome}')
        if result.outcome not in {'SENT_SANDBOX', 'PROVIDER_ACCEPTED', 'SENT', 'DELIVERED'}:
            raise CommandError(f'{result.outcome}: {result.error_code or "NO_PROVIDER_CONFIRMATION"}')
