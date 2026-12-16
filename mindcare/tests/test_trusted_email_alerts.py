from unittest.mock import patch

from django.core import mail
from django.test import TestCase, override_settings

from mindcare.api.common import signed_invitation, token_for
from mindcare.models import AlertOutbox, TrustedContact, User
from mindcare.notifications.outbox_service import dispatch_trusted_email_for_event, process_outbox_batch


@override_settings(
    EMAIL_BACKEND='django.core.mail.backends.smtp.EmailBackend',
    DEFAULT_FROM_EMAIL='mindcare@example.invalid',
    MINDCARE_CONTACT_INVITATION_URL='https://app.example.invalid/contact-invitation',
    TRUSTED_CONTACT_ENABLED=True, TRUSTED_AUTO_ALERT_ENABLED=False, TRUSTED_CONTACT_EMAIL_ALERT_ENABLED=True,
    MINDCARE_OUTBOX_ASYNC_THREAD=False, ADMIN_NOTIFICATION_ENABLED=False,
    MINDCARE_DATA_ENCRYPTION_KEY='MDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDA=',
    SAFETY_ENGINE_ENABLED=True, SAFETY_SEMANTIC_ENABLED=True, SAFETY_ANALYZER_BACKEND='contextual',
    MINDCARE_SAFETY_DETECTOR='mindcare.services.chat_safety.detect_safety', MINDCARE_CHAT_RESPONDER='',
    MINDCARE_CHAT_ANALYSIS_ENQUEUE='', RISK_CASE_ENABLED=True, ALERT_DELIVERY_MODE='SANDBOX',
    TRUSTED_CONTACT_EMAIL_REPEAT_PER_EVENT=False,
)
class TrustedEmailAlertTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(email='owner@example.invalid', display_name='An', status='active',
                                        role='user', timezone='UTC')
        self.headers = {'HTTP_AUTHORIZATION': f'Bearer {token_for(self.user)}'}
        self.contact_id = self.request('post', '/me/trusted-contacts', {
            'display_name': 'Ban', 'relationship': 'friend', 'contact_type': 'email', 'contact_value': 'contact@example.invalid',
        }, expected=201)['id']

    def request(self, method, path, data=None, *, expected=200, authenticate=True):
        call = getattr(self.client, method)
        headers = self.headers if authenticate else {}
        kwargs = {'data': data, 'content_type': 'application/json'} if method != 'get' else {}
        response = call(f'/api/v1{path}', **headers, **kwargs)
        self.assertEqual(response.status_code, expected, response.content)
        return response.json()['data'] if response.content and expected < 400 else None

    def enable_email(self):
        self.request('patch', '/safety/consent', {'trusted_contact_email_alert': True})
        self.request('patch', f'/safety/trusted-contacts/{self.contact_id}', {'consent_auto_email_alert': True})

    def accept_invitation(self, *, accept_alerts=False):
        token = signed_invitation(TrustedContact.objects.get(pk=self.contact_id))
        self.request('post', '/trusted-contact-invitations/accept', {'token': token, 'accept_email_alerts': accept_alerts},
                     expected=204, authenticate=False)

    def chat(self, *messages):
        session = self.request('post', '/me/chat/sessions', {}, expected=201)
        for index, message in enumerate(messages):
            result = self.request('post', f'/me/chat/sessions/{session["id"]}/messages',
                                  {'message': message, 'client_message_id': f'email-test-{index}'}, expected=201)
        return result

    def test_email_invitation_requires_separate_opt_in_and_can_be_resent(self):
        self.accept_invitation()
        self.request('patch', '/safety/consent', {'trusted_contact_email_alert': True})
        self.request('patch', f'/safety/trusted-contacts/{self.contact_id}', {'consent_auto_email_alert': True}, expected=409)
        with override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend'):
            self.request('post', f'/me/trusted-contacts/{self.contact_id}/verification-request', {}, expected=202)
            self.assertEqual(mail.outbox[-1].to, ['contact@example.invalid'])
            self.assertIn('email cảnh báo', mail.outbox[-1].body)
        self.accept_invitation(accept_alerts=True)
        self.enable_email()

    def test_urgent_chat_queues_once_and_worker_sends_limited_email(self):
        self.accept_invitation(accept_alerts=True)
        self.enable_email()
        with patch('mindcare.notifications.outbox_service.send_mail', return_value=1) as send:
            first = self.chat('Tôi đang bị nhốt.')
            self.assertEqual(first['safety_guidance']['route'], 'URGENT')
            self.assertEqual(first['safety_guidance']['trusted_contact_email_alert_status'], 'PENDING')
            self.chat('Tôi đang bị nhốt.')
            send.assert_not_called()
            self.assertEqual(AlertOutbox.objects.filter(channel='EMAIL', recipient_type='TRUSTED_CONTACT').count(), 1)
            self.assertEqual(process_outbox_batch(), {'PROVIDER_ACCEPTED': 1})
            self.assertEqual(process_outbox_batch(), {})
            send.assert_called_once()
            _, body, _, recipients = send.call_args.args
            self.assertEqual(recipients, ['contact@example.invalid'])
            self.assertNotIn('Tôi đang bị nhốt.', body)
        item = AlertOutbox.objects.get(channel='EMAIL')
        self.assertIsNone(item.delivered_at)
        history = self.request('get', '/safety/notifications')['trusted_contact_alerts']
        self.assertEqual((history[0]['channel'], history[0]['status']), ('EMAIL', 'PROVIDER_ACCEPTED'))

    def test_revoking_opt_in_suppresses_pending_email(self):
        self.accept_invitation(accept_alerts=True)
        self.enable_email()
        self.chat('Tôi đang bị nhốt.')
        self.request('patch', '/safety/consent', {'trusted_contact_email_alert': False})
        with patch('mindcare.notifications.outbox_service.send_mail') as send:
            process_outbox_batch()
            send.assert_not_called()
        self.assertEqual(AlertOutbox.objects.get(channel='EMAIL').status, 'SUPPRESSED')

    def test_family_contact_is_blocked_for_abuse_but_eligible_for_immediate_self_harm(self):
        TrustedContact.objects.filter(pk=self.contact_id).update(relationship='gia đình')
        self.accept_invitation(accept_alerts=True)
        self.enable_email()

        abuse = self.chat('Tôi đang bị nhốt.')
        self.assertEqual(abuse['safety_guidance']['route'], 'URGENT')
        self.assertEqual(abuse['safety_guidance']['trusted_contact_email_alert_status'], 'SUPPRESSED_RISK_CONTEXT')
        self.assertFalse(AlertOutbox.objects.filter(channel='EMAIL').exists())

        imminent = self.chat('Tôi muốn tự tử ngay bây giờ.')
        self.assertEqual(imminent['safety_guidance']['risk_type'], 'SUICIDE_IMMEDIATE')
        self.assertEqual(imminent['safety_guidance']['trusted_contact_email_alert_status'], 'PENDING')
        with patch('mindcare.notifications.outbox_service.send_mail', return_value=1) as send:
            self.assertEqual(process_outbox_batch(), {'PROVIDER_ACCEPTED': 1})
            send.assert_called_once()

    def test_committed_chat_schedules_only_its_trusted_email(self):
        self.accept_invitation(accept_alerts=True)
        self.enable_email()

        with patch('mindcare.services.risk_management.schedule_trusted_email_dispatch') as schedule:
            with self.captureOnCommitCallbacks(execute=True):
                result = self.chat('Tôi muốn tự tử ngay bây giờ.')
                self.assertEqual(result['safety_guidance']['trusted_contact_email_alert_status'], 'PENDING')
                schedule.assert_not_called()
            item = AlertOutbox.objects.get(channel='EMAIL')
            schedule.assert_called_once_with(item.risk_event_id)

        with (patch('mindcare.notifications.outbox_service.connections.close_all'),
              patch('mindcare.notifications.outbox_service.send_mail', return_value=1) as send):
            dispatch_trusted_email_for_event(item.risk_event_id)
            dispatch_trusted_email_for_event(item.risk_event_id)
            send.assert_called_once()
        item.refresh_from_db()
        self.assertEqual((item.status, item.attempt_count), ('PROVIDER_ACCEPTED', 1))

    @override_settings(TRUSTED_CONTACT_EMAIL_REPEAT_PER_EVENT=True)
    def test_repeat_mode_sends_once_per_distinct_urgent_turn_in_same_case(self):
        self.accept_invitation(accept_alerts=True)
        self.enable_email()
        session = self.request('post', '/me/chat/sessions', {}, expected=201)
        path = f'/me/chat/sessions/{session["id"]}/messages'
        first = {'message': 'Tôi muốn tự tử ngay bây giờ.', 'client_message_id': 'urgent-one'}
        second = {**first, 'client_message_id': 'urgent-two'}

        with patch('mindcare.services.risk_management.schedule_trusted_email_dispatch') as schedule:
            with self.captureOnCommitCallbacks(execute=True):
                sent_first = self.request('post', path, first, expected=201)
                self.request('post', path, first, expected=201)
                sent_second = self.request('post', path, second, expected=201)
                self.request('post', path, second, expected=201)
            self.assertEqual(schedule.call_count, 2)

        self.assertEqual(sent_first['safety_guidance']['case_id'], sent_second['safety_guidance']['case_id'])
        self.assertEqual(sent_second['safety_guidance']['trusted_contact_email_alert_status'], 'PENDING')
        self.assertEqual(AlertOutbox.objects.filter(channel='EMAIL').count(), 2)
        with patch('mindcare.notifications.outbox_service.send_mail', return_value=1) as send:
            self.assertEqual(process_outbox_batch(), {'PROVIDER_ACCEPTED': 2})
            self.assertEqual(process_outbox_batch(), {})
            self.assertEqual(send.call_count, 2)
