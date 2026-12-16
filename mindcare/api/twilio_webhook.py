"""Authenticated Twilio Messaging delivery callbacks."""
from urllib.parse import urlsplit

from django.conf import settings
from twilio.request_validator import RequestValidator

from mindcare.api.common import api, fail, respond
from mindcare.notifications.outbox_service import apply_sms_delivery_receipt
from mindcare.notifications.twilio_provider import MESSAGE_SID, TWILIO_STATUSES, twilio_callback_url


@api({'POST'})
def twilio_sms_status(request):
    try:
        callback_url = twilio_callback_url()
    except ValueError:
        fail(503, 'TWILIO_WEBHOOK_NOT_CONFIGURED')
    if not callback_url or not settings.TWILIO_AUTH_TOKEN or not settings.TWILIO_ACCOUNT_SID:
        fail(503, 'TWILIO_WEBHOOK_NOT_CONFIGURED')
    if request.content_type != 'application/x-www-form-urlencoded':
        fail(415, 'TWILIO_FORM_REQUIRED')
    signature = request.headers.get('X-Twilio-Signature', '')
    if not signature or request.META.get('QUERY_STRING', '') != urlsplit(callback_url).query:
        fail(403, 'INVALID_TWILIO_SIGNATURE')
    if len(request.body) > 65536:
        fail(413, 'TWILIO_RECEIPT_TOO_LARGE')
    form = request.POST
    if not RequestValidator(settings.TWILIO_AUTH_TOKEN).validate(callback_url, form, signature):
        fail(403, 'INVALID_TWILIO_SIGNATURE')
    if any(len(form.getlist(field)) > 1 for field in ('AccountSid', 'MessageSid', 'MessageStatus', 'ErrorCode')):
        fail(422, 'INVALID_TWILIO_RECEIPT')
    if form.get('AccountSid') and form['AccountSid'] != settings.TWILIO_ACCOUNT_SID:
        fail(403, 'TWILIO_ACCOUNT_MISMATCH')
    sid, status = form.get('MessageSid', ''), form.get('MessageStatus', '').lower()
    if not MESSAGE_SID.fullmatch(sid) or not status:
        fail(422, 'INVALID_TWILIO_RECEIPT')
    if status in TWILIO_STATUSES:
        code = form.get('ErrorCode', '')
        apply_sms_delivery_receipt(
            provider_message_id=sid, delivery_status=status, provider_name='TWILIO',
            error_code=f'TWILIO_{code}' if code.isascii() and code.isdigit() and len(code) <= 8 else '',
        )
    return respond(request, status=204)
