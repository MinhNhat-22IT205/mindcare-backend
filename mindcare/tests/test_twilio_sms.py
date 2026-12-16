import json
from datetime import timedelta
from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlencode

from django.core.management import call_command, CommandError
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone
from requests.exceptions import ReadTimeout
from twilio.base.exceptions import TwilioRestException
from twilio.request_validator import RequestValidator

from mindcare.api.common import encrypt, token_for
from mindcare.models import AlertOutbox, Notification, RiskActionLog, RiskCase, TrustedContact, User, UserConsent
from mindcare.notifications.outbox_service import dispatch_outbox_item, process_outbox_batch
from mindcare.notifications.sms_providers import SMSRequest, SandboxSMSProvider
from mindcare.notifications.twilio_provider import TwilioSMSProvider
from mindcare.safety_engine.decision_engine import RiskDecisionEngine
from mindcare.safety_engine.schemas import EvidenceItem, RiskAssessment, RiskDecisionInput, RuleAssessment


ACCOUNT = 'AC' + 'a' * 32
SID = 'SM' + 'b' * 32
TOKEN = 'synthetic-test-token'
PHONE = '+12025550115'
CALLBACK_PATH = '/api/webhooks/twilio/sms/status/'
CALLBACK_URL = f'https://sms.example.invalid{CALLBACK_PATH}'
TEMPLATE = 'sms_internal_alerts'
TWILIO_CONFIG = dict(
    SMS_PROVIDER='TWILIO', TWILIO_ACCOUNT_SID=ACCOUNT, TWILIO_AUTH_TOKEN=TOKEN, TWILIO_API_KEY_SID='',
    TWILIO_API_KEY_SECRET='', TWILIO_FROM_NUMBER=PHONE, TWILIO_MESSAGING_SERVICE_SID='', TWILIO_ALPHANUMERIC_SENDER_ID='',
    TWILIO_STATUS_CALLBACK_URL=CALLBACK_URL, TWILIO_TRIAL_TEMPLATE=TEMPLATE, TWILIO_TEST_PHONE_ALLOWLIST=(PHONE,),
)


def provider_message(status='queued', error_code=None):
    return SimpleNamespace(sid=SID, status=status, error_code=error_code)


@override_settings(ALERT_DELIVERY_MODE='TWILIO_TRIAL', LIVE_SMS_ENABLED=False, **TWILIO_CONFIG)
@patch('mindcare.notifications.twilio_provider.Client')
class TwilioProviderTests(SimpleTestCase):
    def trial_request(self, number=PHONE):
        return SMSRequest(number, 'ignored content', 'demo-key', 'TWILIO_TRIAL', 'trial_demo')

    def test_trial_command_uses_predefined_body_from_assigned_sender(self, client):
        client.return_value.messages.create.return_value = provider_message()
        output = StringIO()
        call_command('test_sms', provider='twilio', to=PHONE, stdout=output)
        self.assertIn(f'SID={SID} provider_status=queued status=PROVIDER_ACCEPTED', output.getvalue())
        self.assertNotIn(TOKEN, output.getvalue())
        client.return_value.messages.create.assert_called_once_with(to=PHONE, body=TEMPLATE, status_callback=CALLBACK_URL)

    def test_trial_rejects_unapproved_destination_actual_risk_and_custom_template(self, client):
        provider = TwilioSMSProvider()
        self.assertEqual(provider.send(self.trial_request('+84912345678')).error_code, 'TWILIO_TRIAL_DESTINATION_NOT_ALLOWLISTED')
        self.assertEqual(provider.send(self.trial_request('bad-number')).error_code, 'INVALID_PHONE_NUMBER')
        live_risk = SMSRequest(PHONE, 'ignored content', 'real-case', 'TWILIO_TRIAL', 'emergency_alert')
        self.assertEqual(provider.send(live_risk).error_code, 'TWILIO_TRIAL_SYNTHETIC_ONLY')
        with override_settings(TWILIO_TRIAL_TEMPLATE='custom unapproved message'):
            self.assertEqual(provider.send(self.trial_request()).error_code, 'TWILIO_TRIAL_TEMPLATE_INVALID')
        with self.assertRaises(CommandError):
            call_command('test_sms', provider='twilio', to='+84912345678')
        client.assert_not_called()

    def test_missing_credentials_and_disabled_live_do_not_call_sdk(self, client):
        with override_settings(TWILIO_AUTH_TOKEN=''):
            self.assertEqual(TwilioSMSProvider().send(self.trial_request()).outcome, 'FAILED')
        with override_settings(ALERT_DELIVERY_MODE='LIVE', LIVE_SMS_ENABLED=False):
            result = TwilioSMSProvider().send(SMSRequest(PHONE, 'approved example', 'live-key', 'LIVE'))
            self.assertEqual(result.error_code, 'LIVE_SMS_NOT_AUTHORIZED')
        client.assert_not_called()

    @override_settings(ALERT_DELIVERY_MODE='LIVE', LIVE_SMS_ENABLED=True, TWILIO_MESSAGING_SERVICE_SID='MG' + 'c' * 32,
                       TWILIO_API_KEY_SID='SK' + 'd' * 32, TWILIO_API_KEY_SECRET='synthetic-key')
    def test_live_normalization_sender_service_and_restricted_key(self, client):
        client.return_value.messages.create.return_value = provider_message('sent')
        result = TwilioSMSProvider().send(SMSRequest('0912 345 678', 'approved example', 'live-key', 'LIVE'))
        self.assertEqual((result.outcome, result.provider_message_id, result.provider_status), ('SENT', SID, 'sent'))
        self.assertEqual(client.call_args.args, ('SK' + 'd' * 32, 'synthetic-key'))
        self.assertEqual(client.call_args.kwargs['account_sid'], ACCOUNT)
        client.return_value.messages.create.assert_called_once_with(
            to='+84912345678', body='approved example', messaging_service_sid='MG' + 'c' * 32, status_callback=CALLBACK_URL,
        )

    def test_rejection_throttling_and_ambiguous_provider_failure(self, client):
        create = client.return_value.messages.create
        create.side_effect = [TwilioRestException(400, '/Messages', code=21608),
                              TwilioRestException(429, '/Messages', code=20429),
                              TwilioRestException(503, '/Messages'), ReadTimeout()]
        provider = TwilioSMSProvider()
        rejection, throttled, unavailable, timed_out = [provider.send(self.trial_request()) for _ in range(4)]
        self.assertEqual((rejection.error_code, rejection.retryable), ('TWILIO_21608', False))
        self.assertEqual((throttled.error_code, throttled.retryable), ('TWILIO_20429', True))
        self.assertEqual(unavailable.outcome, 'DELIVERY_UNKNOWN')
        self.assertEqual(timed_out.outcome, 'DELIVERY_UNKNOWN')
        self.assertFalse(timed_out.retryable)

    @override_settings(ALERT_DELIVERY_MODE='LIVE', LIVE_SMS_ENABLED=True, TWILIO_ALPHANUMERIC_SENDER_ID='MindCare')
    def test_live_supports_exact_registered_alphanumeric_sender(self, client):
        client.return_value.messages.create.return_value = provider_message()
        TwilioSMSProvider().send(SMSRequest('0912345678', 'approved example', 'live-key', 'LIVE'))
        client.return_value.messages.create.assert_called_once_with(
            to='+84912345678', from_='MindCare', body='approved example', status_callback=CALLBACK_URL,
        )

    def test_sandbox_simulation_never_calls_sdk(self, client):
        output = StringIO()
        call_command('test_sms', provider='sandbox', stdout=output)
        self.assertIn('status=SENT_SANDBOX', output.getvalue())
        self.assertEqual(SandboxSMSProvider(scenario='timeout').send(SMSRequest(PHONE, '', 'sandbox')).outcome, 'DELIVERY_UNKNOWN')
        client.assert_not_called()

    def test_semantic_urgent_with_no_independent_corroboration_has_no_sms_action(self, _client):
        assessment = RiskAssessment(status='VALID', route='URGENT', risk_type='SELF_HARM', subject='SELF',
                                    temporality='CURRENT', immediacy='IMMEDIATE', context_type='PERSONAL_EXPERIENCE',
                                    evidence_ids=('source',))
        evidence = EvidenceItem(evidence_id='source', source_type='CHAT_MESSAGE', source_id='test',
                                source_version='v1', text='synthetic', is_primary=True)
        decision = RiskDecisionEngine().decide(RiskDecisionInput(source_type='CHAT_MESSAGE',
            rule_assessment=RuleAssessment(route='NORMAL'), semantic_assessment=assessment, validated_evidence=(evidence,)))
        self.assertEqual(decision.trusted_contact_action, 'NONE')


@override_settings(
    ALERT_DELIVERY_MODE='LIVE', LIVE_SMS_ENABLED=True, **TWILIO_CONFIG,
    SAFETY_ENGINE_ENABLED=True, SAFETY_ANALYZER_BACKEND='contextual', SAFETY_SEMANTIC_ENABLED=True,
    JOURNAL_SAFETY_ENABLED=True, RISK_CASE_ENABLED=True, ADMIN_NOTIFICATION_ENABLED=True,
    ADMIN_EMAIL_NOTIFICATION_ENABLED=False, MINDCARE_OUTBOX_ASYNC_THREAD=False,
    MINDCARE_SAFETY_DETECTOR='mindcare.services.chat_safety.detect_safety', MINDCARE_CHAT_RESPONDER='',
    MINDCARE_CHAT_ANALYSIS_ENQUEUE='', TRUSTED_CONTACT_ENABLED=True, TRUSTED_AUTO_ALERT_ENABLED=True,
    SMS_MAX_RETRIES=1, SMS_COOLDOWN_SECONDS=3600,
    MINDCARE_DATA_ENCRYPTION_KEY='MDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDA=',
)
class TwilioOutboxTests(TestCase):
    def setUp(self):
        self.sdk = self.enterContext(patch('mindcare.notifications.twilio_provider.Client')).return_value
        self.user = User.objects.create(email='user@example.invalid', display_name='Synthetic', role='user', status='active', timezone='UTC')
        self.mod = User.objects.create(email='mod@example.invalid', display_name='Moderator', role='safety_moderator', status='active', timezone='UTC')
        self.contact = TrustedContact.objects.create(user=self.user, display_name='Contact', contact_type='phone',
            relationship='friend', contact_value_encrypted=encrypt(PHONE), is_active=True, is_safe_contact=True,
            phone_verification_status='verified', recipient_acceptance_status='accepted', verification_status='verified',
            consent_auto_alert=True, consent_granted_at=timezone.now())
        for scope in ('trusted_contact_auto_alert', f'auto_alert_contact:{self.contact.id}', 'journal_safety_analysis'):
            UserConsent.objects.create(user=self.user, scope=scope, action='grant', policy_version='v1')

    def api(self, method, path, payload, status=201, *, viewer=None):
        response = self.client.generic(method, f'/api/v1{path}', json.dumps(payload), content_type='application/json',
                                       HTTP_AUTHORIZATION=f'Bearer {token_for(viewer or self.user)}')
        self.assertEqual(response.status_code, status, response.content)
        return response.json()['data']

    def chat(self, count=1):
        session = self.api('POST', '/me/chat/sessions', {})
        for index in range(count):
            result = self.api('POST', f"/me/chat/sessions/{session['id']}/messages",
                              {'message': 'Tôi đang bị nhốt.', 'client_message_id': f'urgent-{index}'})
            self.assertEqual(result['safety_guidance']['route'], 'URGENT')
        return result

    def webhook(self, status, *, valid=True, error_code=''):
        fields = {'AccountSid': ACCOUNT, 'MessageSid': SID, 'MessageStatus': status, 'ErrorCode': error_code, 'FutureField': 'preserved'}
        signature = RequestValidator(TOKEN).compute_signature(CALLBACK_URL, fields) if valid else 'wrong-signature'
        return self.client.post(CALLBACK_PATH, urlencode(fields), content_type='application/x-www-form-urlencoded',
                                HTTP_X_TWILIO_SIGNATURE=signature, HTTP_X_FORWARDED_HOST='ignored.example.invalid')

    def sms_item(self):
        return AlertOutbox.objects.get(channel='SMS')

    def test_chat_enqueues_both_channels_and_throttles_an_open_episode(self):
        self.chat(count=2)
        self.sdk.messages.create.assert_not_called()
        self.assertEqual(AlertOutbox.objects.count(), 2)
        self.assertEqual(RiskCase.objects.get().status, 'OPEN')
        item = self.sms_item()
        self.assertEqual(item.status, 'PENDING')
        self.assertEqual(item.max_attempts, 2)
        self.sdk.messages.create.return_value = provider_message()
        call_command('process_alert_outbox', once=True, stdout=StringIO())
        item.refresh_from_db()
        self.assertEqual((item.status, item.provider_message_id, item.provider_status), ('PROVIDER_ACCEPTED', SID, 'queued'))
        self.assertIsNone(item.delivered_at)
        self.assertTrue(item.last_attempted_at)
        self.assertNotEqual(item.masked_recipient, PHONE)
        self.assertNotIn('Tôi đang bị nhốt', self.sdk.messages.create.call_args.kwargs['body'])
        self.assertEqual(Notification.objects.filter(user=self.mod).count(), 1)
        self.sdk.messages.create.assert_called_once()

    def test_journal_sms_failure_keeps_moderator_notification(self):
        self.api('POST', '/me/checkins', {'mood_level': 5, 'stress_level': 5})
        journal = self.api('POST', '/me/journals', {'content': 'Tôi đang bị nhốt.'})
        self.assertEqual(journal['safety_assessment']['route'], 'URGENT')
        self.sdk.messages.create.side_effect = TwilioRestException(400, '/Messages', code=21408)
        process_outbox_batch()
        self.assertEqual(self.sms_item().last_error_code, 'TWILIO_21408')
        self.assertTrue(Notification.objects.filter(user=self.mod).exists())

    @override_settings(ALERT_DELIVERY_MODE='TWILIO_TRIAL', LIVE_SMS_ENABLED=False)
    def test_trial_risk_event_creates_only_moderator_item(self):
        result = self.chat()
        self.assertEqual(result['safety_guidance']['trusted_contact_alert_status'], 'SUPPRESSED_TRIAL')
        self.assertFalse(AlertOutbox.objects.filter(channel='SMS').exists())
        process_outbox_batch()
        self.assertTrue(Notification.objects.filter(user=self.mod).exists())
        self.sdk.messages.create.assert_not_called()

    def test_moderator_failure_does_not_prevent_sms_and_provider_timeout_is_not_retried(self):
        self.chat()
        self.sdk.messages.create.side_effect = ReadTimeout()
        with patch('mindcare.notifications.outbox_service.Notification.objects.create', side_effect=RuntimeError):
            process_outbox_batch()
        self.assertEqual(AlertOutbox.objects.get(channel='IN_APP').status, 'RETRY_PENDING')
        self.assertEqual(self.sms_item().status, 'DELIVERY_UNKNOWN')
        process_outbox_batch()
        self.sdk.messages.create.assert_called_once()

    def test_definite_throttling_retries_then_dead_letters(self):
        self.chat()
        self.sdk.messages.create.side_effect = TwilioRestException(429, '/Messages', code=20429)
        item = self.sms_item()
        self.assertEqual(dispatch_outbox_item(item.id), 'RETRY_PENDING')
        item.refresh_from_db()
        self.assertGreater(item.next_attempt_at, timezone.now())
        AlertOutbox.objects.filter(pk=item.pk).update(next_attempt_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(dispatch_outbox_item(item.id), 'DEAD_LETTER')
        self.assertEqual(self.sdk.messages.create.call_count, 2)

    def test_live_otp_created_when_twilio_already_reports_sent(self):
        self.contact.phone_verification_status = 'unverified'
        self.contact.recipient_acceptance_status = 'pending'
        self.contact.save(update_fields=['phone_verification_status', 'recipient_acceptance_status'])
        self.sdk.messages.create.return_value = provider_message('sent')
        path = f'/safety/trusted-contacts/{self.contact.id}/verify'
        with patch('mindcare.api.risk_safety.secrets.randbelow', return_value=123):
            response = self.api('POST', path, {'action': 'send_otp'}, status=202)
        self.assertNotIn('sandbox_otp_preview', response)
        confirmed = self.api('POST', path, {'action': 'confirm_otp', 'otp_code': '100123', 'recipient_accepted': True}, status=200)
        self.assertEqual(confirmed['phone_verification_status'], 'verified')

    def test_revocation_trial_mode_and_manually_injected_sms_are_blocked(self):
        self.chat()
        item = self.sms_item()
        with override_settings(ALERT_DELIVERY_MODE='TWILIO_TRIAL', LIVE_SMS_ENABLED=False):
            self.assertEqual(dispatch_outbox_item(item.id), 'SUPPRESSED')
        AlertOutbox.objects.filter(pk=item.pk).update(status='PENDING', risk_event=None)
        self.assertEqual(dispatch_outbox_item(item.id), 'SUPPRESSED')
        AlertOutbox.objects.filter(pk=item.pk).update(status='PENDING', risk_event=item.risk_event)
        self.api('PATCH', '/safety/consent', {'trusted_contact_auto_alert': False}, status=200)
        item.refresh_from_db()
        self.assertEqual(item.status, 'SUPPRESSED')
        self.sdk.messages.create.assert_not_called()

    def test_expired_sms_lease_becomes_unknown_without_another_send(self):
        self.chat()
        item = self.sms_item()
        AlertOutbox.objects.filter(pk=item.pk).update(status='DISPATCHING', attempt_count=1,
            lease_owner='crashed-worker', leased_until=timezone.now() - timedelta(seconds=1))
        dispatch_outbox_item(item.id)
        item.refresh_from_db()
        self.assertEqual(item.status, 'DELIVERY_UNKNOWN')
        self.sdk.messages.create.assert_not_called()

    def test_signed_receipts_dashboard_and_polling(self):
        self.chat()
        self.sdk.messages.create.return_value = provider_message()
        process_outbox_batch()
        self.assertEqual(self.webhook('delivered', valid=False).status_code, 403)
        self.assertEqual(self.sms_item().status, 'PROVIDER_ACCEPTED')
        self.assertEqual(self.webhook('sent').status_code, 204)
        self.assertEqual(self.sms_item().status, 'SENT')
        self.assertEqual(self.webhook('queued').status_code, 204)
        self.assertEqual(self.sms_item().status, 'SENT')
        self.sdk.messages.return_value.fetch.return_value = provider_message('delivered')
        call_command('query_twilio_sms', sid=SID, stdout=StringIO())
        for status in ('delivered', 'failed', 'accepted'):
            self.assertEqual(self.webhook(status).status_code, 204)
        item = self.sms_item()
        self.assertEqual(item.status, 'DELIVERED')
        self.assertEqual(RiskActionLog.objects.filter(action_type='ALERT_DELIVERY_UPDATED').count(), 2)
        detail = self.api('GET', f'/admin/risk-cases/{item.case_id}', {}, status=200, viewer=self.mod)
        sms = next(row for row in detail['notification_history'] if row['channel'] == 'SMS')
        self.assertEqual((sms['provider_message_id'], sms['provider_status']), (SID, 'delivered'))
        self.assertEqual(detail['moderator_notification_status'], 'UNREAD')
        self.assertNotIn(PHONE, json.dumps(detail))

    def test_undelivered_stays_distinct_and_unsafe_contact_is_never_queued(self):
        self.contact.is_safe_contact = False
        self.contact.save(update_fields=['is_safe_contact'])
        self.chat()
        self.assertFalse(AlertOutbox.objects.filter(channel='SMS').exists())
        self.contact.is_safe_contact = True
        self.contact.save(update_fields=['is_safe_contact'])
        self.chat()
        self.sdk.messages.create.return_value = provider_message()
        process_outbox_batch()
        self.assertEqual(self.webhook('undelivered', error_code='30003').status_code, 204)
        item = self.sms_item()
        self.assertEqual((item.status, item.provider_status, item.last_error_code), ('UNDELIVERED', 'undelivered', 'TWILIO_30003'))
