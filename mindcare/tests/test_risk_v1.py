import json
import time
from uuid import UUID
from unittest.mock import Mock, patch

from django.test import TestCase, override_settings

from mindcare.api.common import encrypt, token_for
from mindcare.models import AlertOutbox, CheckIn, RiskActionLog, RiskCase, RiskEvent, TrustedContact, User, UserConsent
from mindcare.notifications.outbox_service import compute_webhook_signature, dispatch_outbox_item, is_contact_eligible_for_auto_sms
from mindcare.notifications.sms_providers import SandboxSMSProvider, SMSResult, clear_sandbox_sms_ledger
from mindcare.safety_engine.schemas import RiskAssessment


@override_settings(
    MINDCARE_DATA_ENCRYPTION_KEY='MDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDA=',
    MINDCARE_SAFETY_DETECTOR='mindcare.services.chat_safety.detect_safety',
    MINDCARE_CHAT_RESPONDER='', MINDCARE_CHAT_ANALYSIS_ENQUEUE='',
    SAFETY_ENGINE_ENABLED=True, SAFETY_ANALYZER_BACKEND='contextual', SAFETY_SEMANTIC_ENABLED=True,
    JOURNAL_SAFETY_ENABLED=True, RISK_CASE_ENABLED=True, ADMIN_NOTIFICATION_ENABLED=False,
    TRUSTED_CONTACT_ENABLED=True, TRUSTED_AUTO_ALERT_ENABLED=True,
    ALERT_DELIVERY_MODE='SANDBOX', LIVE_SMS_ENABLED=False, SMS_PROVIDER='SANDBOX',
)
class RiskV1Tests(TestCase):
    def setUp(self):
        self.user = self.make_user('user')
        self.addCleanup(clear_sandbox_sms_ledger)

    @staticmethod
    def make_user(role):
        return User.objects.create(email=f'{role}@example.invalid', display_name=role, role=role, status='active', timezone='UTC')

    def call(self, method, path, data=None, actor=None, expected=200):
        response = self.client.generic(method, '/api/v1' + path,
            json.dumps(data or {}), content_type='application/json',
            HTTP_AUTHORIZATION=f'Bearer {token_for(actor or self.user)}')
        self.assertEqual(response.status_code, expected, response.content)
        return response.json().get('data') if response.content else None

    def phone(self, number='+12025550112'):
        row = self.call('POST', '/safety/trusted-contacts', {
            'contact_name': 'Test contact', 'relationship': 'friend', 'phone_number': number,
        }, expected=201)
        return f"/safety/trusted-contacts/{row['id']}"

    def create_case(self):
        return RiskCase.objects.create(user=self.user, current_priority='URGENT', highest_priority='URGENT', risk_type='SELF_HARM')

    def create_outbox(self, contact, **fields):
        return AlertOutbox.objects.create(case=self.create_case(), recipient_type='TRUSTED_CONTACT',
            recipient_id=contact.id, channel='SMS', event_type='URGENT', idempotency_key=f'test:{contact.id}', **fields)

    @override_settings(TRUSTED_CONTACT_OTP_MAX_ATTEMPTS=2)
    def test_otp_failures_are_persisted_and_old_challenge_cannot_be_reused(self):
        path = self.phone() + '/verify'
        otp = self.call('POST', path, {'action': 'send_otp'}, expected=202)['sandbox_otp_preview']
        self.call('POST', path, {'action': 'confirm_otp', 'otp_code': otp}, expected=422)
        wrong = {'action': 'confirm_otp', 'otp_code': '000000', 'recipient_accepted': True}
        self.call('POST', path, wrong, expected=400)
        self.assertEqual(TrustedContact.objects.get().otp_attempt_count, 1)
        self.call('POST', path, wrong, expected=429)
        self.call('POST', path, {**wrong, 'otp_code': otp}, expected=400)
        self.assertEqual(TrustedContact.objects.get().phone_verification_status, 'failed')

    def test_sandbox_verification_never_qualifies_for_live_and_requires_separate_consent(self):
        path = self.phone()
        verify = path + '/verify'
        otp = self.call('POST', verify, {'action': 'send_otp'}, expected=202)['sandbox_otp_preview']
        with override_settings(ALERT_DELIVERY_MODE='LIVE', LIVE_SMS_ENABLED=True):
            self.call('POST', verify, {'action': 'confirm_otp', 'otp_code': otp, 'recipient_accepted': True}, expected=400)
        self.call('POST', verify, {'action': 'confirm_otp', 'otp_code': otp, 'recipient_accepted': True})
        self.call('PATCH', path, {'consent_auto_alert': True}, expected=409)
        self.call('PATCH', '/safety/consent', {'trusted_contact_auto_alert': True})
        self.assertTrue(self.call('PATCH', path, {'consent_auto_alert': True})['effective_auto_alert'])
        contact = TrustedContact.objects.get()
        self.assertEqual(contact.verification_status, 'pending')
        with override_settings(ALERT_DELIVERY_MODE='LIVE', LIVE_SMS_ENABLED=True):
            self.assertFalse(is_contact_eligible_for_auto_sms(self.user, contact)[0])
        self.assertTrue(is_contact_eligible_for_auto_sms(self.user, contact)[0])
        item = self.create_outbox(contact)
        self.assertEqual(dispatch_outbox_item(item.id, sms_provider=SandboxSMSProvider()), 'SENT_SANDBOX')

    def test_sandbox_rejects_other_destinations(self):
        path = self.phone('+12025550212')
        self.call('POST', path + '/verify', {'action': 'send_otp'}, expected=422)
        self.assertFalse(TrustedContact.objects.get().otp_code_hash)

    def test_simultaneous_consent_entries_prefer_revocation(self):
        fields = {'user': self.user, 'scope': 'journal_safety_analysis', 'policy_version': 'test'}
        grant = UserConsent.objects.create(id=UUID(int=2), action='grant', **fields)
        revoke = UserConsent.objects.create(id=UUID(int=1), action='revoke', **fields)
        UserConsent.objects.filter(pk=revoke.pk).update(recorded_at=grant.recorded_at)
        self.assertFalse(self.call('GET', '/safety/consent')['flat']['journal_safety_analysis'])
        self.assertFalse(self.call('GET', '/me/consents')['effective_scopes']['journal_safety_analysis'])

    def test_address_edit_invalidates_otp_and_reporting_suppresses_pending_delivery(self):
        path = self.phone()
        verify = path + '/verify'
        otp = self.call('POST', verify, {'action': 'send_otp'}, expected=202)['sandbox_otp_preview']
        contact = TrustedContact.objects.get()
        self.call('PATCH', f'/me/trusted-contacts/{contact.id}', {'contact_value': '+12025550113'})
        self.call('POST', verify, {'action': 'confirm_otp', 'otp_code': otp, 'recipient_accepted': True}, expected=400)
        item = self.create_outbox(contact)
        self.call('POST', path + '/report-unsafe')
        item.refresh_from_db()
        self.assertEqual(item.status, 'SUPPRESSED')
        self.call('POST', verify, {'action': 'send_otp'}, expected=409)

    def test_delivery_retry_revalidates_global_consent(self):
        path = self.phone()
        verify = path + '/verify'
        otp = self.call('POST', verify, {'action': 'send_otp'}, expected=202)['sandbox_otp_preview']
        self.call('POST', verify, {'action': 'confirm_otp', 'otp_code': otp, 'recipient_accepted': True})
        self.call('PATCH', '/safety/consent', {'trusted_contact_auto_alert': True})
        self.call('PATCH', path, {'consent_auto_alert': True})
        item = self.create_outbox(TrustedContact.objects.get())
        provider = Mock()
        provider.send.return_value = SMSResult(outcome='FAILED', provider_name='test', retryable=True)
        self.assertEqual(dispatch_outbox_item(item.id, sms_provider=provider), 'RETRY_PENDING')
        self.call('PATCH', '/safety/consent', {'trusted_contact_auto_alert': False})
        item.refresh_from_db()
        self.assertEqual(item.status, 'SUPPRESSED')
        provider.send.assert_called_once()

    @override_settings(SMS_WEBHOOK_SIGNING_SECRET='test-webhook-secret')
    def test_delivery_receipt_requires_signature_and_replays_do_not_regress(self):
        self.phone()
        item = self.create_outbox(TrustedContact.objects.get(), delivery_mode='LIVE', status='PROVIDER_ACCEPTED', provider_message_id='test-receipt')
        path = '/api/v1/webhooks/sms/delivery'
        self.assertEqual(self.client.post(path, {}, content_type='application/json').status_code, 401)
        timestamp = str(int(time.time()))
        for status in ('delivered', 'delivered', 'failed'):
            body = json.dumps({'provider_message_id': 'test-receipt', 'status': status}).encode('utf-8')
            response = self.client.post(path, body, content_type='application/json',
                HTTP_X_MINDCARE_WEBHOOK_TIMESTAMP=timestamp,
                HTTP_X_MINDCARE_WEBHOOK_SIGNATURE=compute_webhook_signature('test-webhook-secret', timestamp, body))
            self.assertEqual(response.status_code, 200)
        item.refresh_from_db()
        self.assertEqual(item.status, 'DELIVERED')
        self.assertEqual(RiskActionLog.objects.filter(action_type='ALERT_DELIVERY_UPDATED').count(), 1)

    def test_staff_permissions_and_chat_retry(self):
        admin = self.make_user('admin')
        moderator = self.make_user('safety_moderator')
        session = self.call('POST', '/me/chat/sessions', expected=201)
        path = f"/me/chat/sessions/{session['id']}/messages"
        turn = {'message': 'Tôi đang bị nhốt.', 'client_message_id': 'risk-test'}
        reply = self.call('POST', path, turn, expected=201)
        self.assertEqual(reply['safety_guidance']['ui_mode'], 'urgent_crisis')
        self.assertEqual(self.call('POST', path, turn, expected=201)['assistant_message']['id'], reply['assistant_message']['id'])
        self.assertEqual(RiskEvent.objects.count(), 1)
        case = RiskCase.objects.get()
        case.moderator_notes = encrypt('Private moderator note')
        case.save(update_fields=['moderator_notes'])
        detail_path = f'/admin/risk-cases/{case.id}'
        self.call('GET', detail_path, expected=403)
        self.assertEqual(self.call('GET', detail_path, actor=admin)['moderator_notes'], '')
        self.call('PATCH', detail_path, {'moderator_note': 'Private note'}, actor=admin, expected=403)
        self.call('POST', detail_path + '/assign', {'moderator_id': str(moderator.id)}, actor=admin)
        self.assertEqual(self.call('GET', detail_path, actor=moderator)['minimal_evidence'], [])
        self.call('PATCH', '/safety/consent', {'human_review_disclosure': True})
        evidence = self.call('GET', detail_path, actor=moderator)['minimal_evidence']
        self.assertTrue(any(item['available'] for item in evidence))
        self.call('PATCH', '/safety/consent', {'human_review_disclosure': False})
        self.assertEqual(self.call('GET', detail_path, actor=moderator)['minimal_evidence'], [])
        self.call('POST', detail_path + '/acknowledge', actor=moderator)
        self.call('PATCH', detail_path + '/update', {'status': 'IN_PROGRESS'}, actor=moderator)
        self.call('POST', detail_path + '/resolve', {'resolution_code': 'REVIEW_COMPLETED'}, actor=moderator)

    def test_admin_can_manage_case_workflow_without_moderator_access(self):
        admin = self.make_user('admin')
        moderator = self.make_user('safety_moderator')
        case = self.create_case()
        path = f'/admin/risk-cases/{case.id}'
        self.call('POST', path + '/acknowledge', expected=403)
        self.call('POST', path + '/resolve', {'resolution_code': 'OTHER'}, expected=403)
        self.call('POST', path + '/reopen', expected=403)
        self.call('POST', path + '/reopen', actor=admin, expected=409)

        acknowledged = self.call('POST', path + '/acknowledge', actor=admin)
        self.assertEqual(acknowledged['status'], 'ACKNOWLEDGED')
        self.assertIsNone(acknowledged['assigned_moderator'])
        item = AlertOutbox.objects.create(
            case=case, channel='EMAIL', recipient_type='TRUSTED_CONTACT',
            recipient_id=self.user.id, event_type='URGENT', idempotency_key='admin-workflow-test',
        )
        closed = self.call('POST', path + '/resolve', {'resolution_code': 'OTHER'}, actor=admin)
        self.assertEqual(closed['status'], 'RESOLVED')
        self.assertTrue(closed['viewer_permissions']['can_reopen'])
        self.assertFalse(closed['viewer_permissions']['can_resolve'])
        self.assertFalse(self.call('GET', '/admin/risk-cases?status=ACTIVE', actor=admin)['items'])
        self.assertEqual(self.call('GET', '/admin/risk-cases?status=RESOLVED', actor=admin)['total'], 1)
        item.refresh_from_db()
        self.assertEqual(item.status, 'SUPPRESSED')

        reopened = self.call('POST', path + '/reopen', actor=admin)
        self.assertEqual(reopened['status'], 'FOLLOW_UP')
        self.assertIsNone(reopened['resolved_at'])
        self.assertIsNone(reopened['resolution_code'])
        self.assertTrue(reopened['viewer_permissions']['can_resolve'])
        self.assertFalse(reopened['viewer_permissions']['can_update_notes'])
        self.assertFalse(reopened['viewer_permissions']['can_view_sensitive_evidence'])
        self.assertEqual(self.call('GET', '/admin/risk-cases?status=ACTIVE', actor=admin)['total'], 1)
        self.assertEqual(AlertOutbox.objects.filter(case=case).count(), 1)
        item.refresh_from_db()
        self.assertEqual(item.status, 'SUPPRESSED')
        self.call('POST', path + '/reopen', actor=admin, expected=409)
        self.assertEqual(case.action_logs.filter(action_type='CASE_REOPENED', actor=admin).count(), 1)

        self.call('POST', path + '/resolve',
                  {'resolution_code': 'OTHER', 'resolution_note': 'Private closure note'}, actor=admin, expected=403)
        self.call('POST', path + '/resolve',
                  {'resolution_code': 'OTHER', 'resolution_note': 'Private closure note'}, actor=moderator)
        newer = self.create_case()
        self.call('POST', path + '/reopen', actor=admin, expected=409)
        self.call('POST', f'/admin/risk-cases/{newer.id}/resolve', {'resolution_code': 'OTHER'}, actor=admin)
        reopened = self.call('POST', path + '/reopen', actor=admin)
        admin_log = reopened['action_timeline'][0]
        self.assertEqual(admin_log['action_type'], 'CASE_REOPENED')
        self.assertEqual(admin_log['previous_resolution_note'], '')
        self.assertNotIn('encrypted_resolution_note', admin_log['details'])
        moderator_log = self.call('GET', path, actor=moderator)['action_timeline'][0]
        self.assertEqual(moderator_log['previous_resolution_note'], 'Private closure note')

    def test_long_journal_checks_the_end_and_deduplicates(self):
        self.call('POST', '/me/checkins', {'mood_level': 5, 'stress_level': 5}, expected=201)
        self.call('PATCH', '/safety/consent', {'journal_safety_analysis': True})
        journal = self.call('POST', '/me/journals', {
            'content': 'Hôm nay mình đi học. ' * 110 + 'Tôi đang bị nhốt.',
        }, expected=201)
        self.assertEqual(journal['safety_assessment']['route'], 'URGENT')
        self.assertEqual(RiskEvent.objects.filter(source_type='JOURNAL').count(), 1)
        repeat = self.call('PATCH', f"/me/journals/{journal['id']}", {'title': journal['title']})
        self.assertTrue(repeat['safety_assessment']['deduplicated'])
        self.assertEqual(RiskEvent.objects.filter(source_type='JOURNAL').count(), 1)

    @override_settings(CHECKIN_SAFETY_ENABLED=True)
    def test_checkin_saved_when_analysis_consent_is_revoked_midflight(self):
        UserConsent.objects.create(user=self.user, scope='ai_checkin', action='grant', policy_version='test')

        def revoke_during_analysis(_request):
            UserConsent.objects.create(user=self.user, scope='ai_checkin', action='revoke', policy_version='test')
            return RiskAssessment(status='VALID', route='SUPPORT')

        with patch('mindcare.safety_engine.orchestrator.get_risk_analyzer') as factory:
            factory.return_value.analyze.side_effect = revoke_during_analysis
            self.call('POST', '/me/checkins', {
                'mood_level': 3, 'stress_level': 6, 'allow_ai_personalize': True,
            }, expected=201)
        self.assertTrue(CheckIn.objects.filter(user=self.user).exists())
        self.assertFalse(RiskEvent.objects.filter(user=self.user, source_type='EMOTIONAL_CHECKIN').exists())
