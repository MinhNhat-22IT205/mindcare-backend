from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from requests.exceptions import RequestException
from twilio.base.exceptions import TwilioException

from mindcare.models import AlertOutbox
from mindcare.notifications.outbox_service import apply_sms_delivery_receipt
from mindcare.notifications.twilio_provider import MESSAGE_SID, TwilioSMSProvider


class Command(BaseCommand):
    help = 'Fetch one Twilio SMS status and reconcile any matching production outbox row.'

    def add_arguments(self, parser):
        parser.add_argument('--sid', required=True)

    def handle(self, *args, **options):
        sid = options['sid']
        if not MESSAGE_SID.fullmatch(sid):
            raise CommandError('Expected a Twilio SMS Message SID.')
        live = settings.ALERT_DELIVERY_MODE == 'LIVE'
        if live and not AlertOutbox.objects.filter(provider_name='TWILIO', provider_message_id=sid,
                                                   channel='SMS', delivery_mode='LIVE').exists():
            raise CommandError('This SID has no production SMS outbox record.')
        try:
            result = TwilioSMSProvider().fetch_status(sid)
        except (TwilioException, RequestException, OSError, ValueError):
            raise CommandError('Twilio status lookup failed. Check the account, credentials and SID.') from None
        if result.provider_message_id != sid:
            raise CommandError('Twilio did not confirm the requested SID.')
        if live:
            apply_sms_delivery_receipt(provider_name='TWILIO', provider_message_id=sid,
                                       delivery_status=result.provider_status, error_code=result.error_code)
        self.stdout.write(f'SID={sid} provider_status={result.provider_status} status={result.outcome}')
