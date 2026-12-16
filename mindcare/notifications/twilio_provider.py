"""Twilio Programmable Messaging adapter for the existing SMS provider interface."""
import logging
import re
from urllib.parse import urlsplit

from django.conf import settings
from requests.exceptions import ConnectTimeout, RequestException
from twilio.base.exceptions import TwilioException, TwilioRestException
from twilio.http.http_client import TwilioHttpClient
from twilio.rest import Client

from mindcare.notifications.sms_providers import SMSProvider, SMSRequest, SMSResult, normalize_sms_phone


TRIAL_TEMPLATES = frozenset({
    'sms_2fa', 'sms_appointment_reminders', 'sms_order_confirmation', 'sms_delivery_updates',
    'sms_customer_support', 'sms_marketing_promotions', 'sms_event_notifications', 'sms_account_alerts',
    'sms_feedback_surveys', 'sms_internal_alerts',
})
MESSAGE_SID = re.compile(r'SM[0-9a-fA-F]{32}')
TWILIO_STATUSES = {
    'accepted': 'PROVIDER_ACCEPTED', 'scheduled': 'PROVIDER_ACCEPTED', 'queued': 'PROVIDER_ACCEPTED',
    'sending': 'PROVIDER_ACCEPTED', 'sent': 'SENT', 'delivered': 'DELIVERED', 'failed': 'FAILED',
    'undelivered': 'UNDELIVERED', 'canceled': 'FAILED',
}
_http_logger = logging.Logger('mindcare.twilio.http', level=logging.CRITICAL)
_http_logger.addHandler(logging.NullHandler())


def twilio_callback_url() -> str:
    value = settings.TWILIO_STATUS_CALLBACK_URL
    if value:
        parts = urlsplit(value)
        if (parts.scheme != 'https' or not parts.hostname or parts.username or parts.password or parts.fragment):
            raise ValueError('TWILIO_CALLBACK_URL_INVALID')
    return value


def _provider_error(code) -> str:
    return f'TWILIO_{code}' if str(code).isascii() and str(code).isdigit() and len(str(code)) <= 8 else ''


class TwilioSMSProvider(SMSProvider):
    NAME = 'TWILIO'

    def _client(self):
        account_sid = settings.TWILIO_ACCOUNT_SID
        key_sid = settings.TWILIO_API_KEY_SID
        key_secret = settings.TWILIO_API_KEY_SECRET
        if not re.fullmatch(r'AC[0-9a-fA-F]{32}', account_sid):
            raise ValueError('TWILIO_ACCOUNT_SID_REQUIRED')
        if bool(key_sid) != bool(key_secret) or (key_sid and not re.fullmatch(r'SK[0-9a-fA-F]{32}', key_sid)):
            raise ValueError('TWILIO_API_KEY_INVALID')
        password = key_secret if key_sid else settings.TWILIO_AUTH_TOKEN
        if not password:
            raise ValueError('TWILIO_CREDENTIALS_MISSING')
        return Client(key_sid or account_sid, password, account_sid=account_sid,
                      http_client=TwilioHttpClient(timeout=10, logger=_http_logger, max_retries=0))

    def _send_fields(self, request: SMSRequest) -> dict:
        mode = settings.ALERT_DELIVERY_MODE
        if settings.SMS_PROVIDER.upper() != self.NAME or mode != request.delivery_mode:
            raise ValueError('TWILIO_MODE_NOT_AUTHORIZED')
        phone = normalize_sms_phone(request.to_phone)
        fields = {'to': phone}
        if mode == 'TWILIO_TRIAL':
            if request.purpose != 'trial_demo':
                raise ValueError('TWILIO_TRIAL_SYNTHETIC_ONLY')
            if phone not in settings.TWILIO_TEST_PHONE_ALLOWLIST:
                raise ValueError('TWILIO_TRIAL_DESTINATION_NOT_ALLOWLISTED')
            template = settings.TWILIO_TRIAL_TEMPLATE
            if template not in TRIAL_TEMPLATES:
                raise ValueError('TWILIO_TRIAL_TEMPLATE_INVALID')
            # Trial uses its assigned sender and the documented template name in Body.
            fields['body'] = template
        elif mode == 'LIVE' and settings.LIVE_SMS_ENABLED and request.purpose in {'emergency_alert', 'contact_verification'}:
            service_sid = settings.TWILIO_MESSAGING_SERVICE_SID
            if service_sid:
                if not re.fullmatch(r'MG[0-9a-fA-F]{32}', service_sid):
                    raise ValueError('TWILIO_MESSAGING_SERVICE_INVALID')
                fields['messaging_service_sid'] = service_sid
            elif sender_id := settings.TWILIO_ALPHANUMERIC_SENDER_ID:
                if not re.fullmatch(r'(?=.*[A-Za-z])[A-Za-z0-9 ]{1,11}', sender_id):
                    raise ValueError('TWILIO_ALPHANUMERIC_SENDER_INVALID')
                fields['from_'] = sender_id
            elif settings.TWILIO_FROM_NUMBER:
                fields['from_'] = normalize_sms_phone(settings.TWILIO_FROM_NUMBER)
            else:
                raise ValueError('TWILIO_SENDER_REQUIRED')
            fields['body'] = request.message
        else:
            raise ValueError('LIVE_SMS_NOT_AUTHORIZED')
        if callback := twilio_callback_url():
            if not settings.TWILIO_AUTH_TOKEN:
                raise ValueError('TWILIO_CALLBACK_AUTH_TOKEN_REQUIRED')
            fields['status_callback'] = callback
        return fields

    def send(self, request: SMSRequest) -> SMSResult:
        try:
            fields = self._send_fields(request)
            client = self._client()
        except ValueError as exc:
            return SMSResult('FAILED', self.NAME, error_code=str(exc))
        try:
            message = client.messages.create(**fields)
        except TwilioRestException as exc:
            code = _provider_error(exc.code) or f'TWILIO_HTTP_{exc.status}'
            if exc.status == 429:
                return SMSResult('FAILED', self.NAME, error_code=code, retryable=True)
            if exc.status == 408 or (exc.status is not None and exc.status >= 500):
                return SMSResult('DELIVERY_UNKNOWN', self.NAME, error_code=code)
            return SMSResult('FAILED', self.NAME, error_code=code)
        except ConnectTimeout:
            return SMSResult('FAILED', self.NAME, error_code='TWILIO_CONNECT_TIMEOUT', retryable=True)
        except (RequestException, TwilioException, TimeoutError, OSError, ValueError):
            return SMSResult('DELIVERY_UNKNOWN', self.NAME, error_code='TWILIO_RESPONSE_UNCERTAIN')
        return self._message_result(message)

    def fetch_status(self, sid: str) -> SMSResult:
        if not MESSAGE_SID.fullmatch(sid):
            raise ValueError('TWILIO_MESSAGE_SID_INVALID')
        if (settings.SMS_PROVIDER.upper() != self.NAME
                or settings.ALERT_DELIVERY_MODE not in {'TWILIO_TRIAL', 'LIVE'}):
            raise ValueError('TWILIO_MODE_NOT_AUTHORIZED')
        return self._message_result(self._client().messages(sid).fetch())

    def _message_result(self, message) -> SMSResult:
        sid = message.sid or ''
        if not MESSAGE_SID.fullmatch(sid):
            return SMSResult('DELIVERY_UNKNOWN', self.NAME, error_code='TWILIO_MESSAGE_SID_MISSING')
        raw_status = str(message.status or '').lower()
        return SMSResult(TWILIO_STATUSES.get(raw_status, 'DELIVERY_UNKNOWN'), self.NAME, sid,
                         error_code=_provider_error(message.error_code), provider_status=raw_status[:32])
