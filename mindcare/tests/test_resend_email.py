"""Resend HTTPS email backend + delivery-gate tests (fake HTTP, no network)."""
import io
import json
from unittest.mock import patch
from urllib.error import HTTPError

from django.core.mail import EmailMessage, EmailMultiAlternatives
from django.test import SimpleTestCase, override_settings

from mindcare.notifications.email_alerts import email_alert_delivery_available
from mindcare.notifications.resend_backend import ResendEmailBackend

RESEND = 'mindcare.notifications.resend_backend.ResendEmailBackend'
SMTP = 'django.core.mail.backends.smtp.EmailBackend'


class _FakeResponse:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return b'{"id":"fake"}'


@override_settings(RESEND_API_KEY='re_test_dummy', EMAIL_TIMEOUT=10)
class ResendBackendTests(SimpleTestCase):
    def message(self, **kw):
        return EmailMessage('Subject', 'Body text', 'MindCare <no-reply@example.invalid>',
                            ['to@example.invalid'], **kw)

    def test_payload_and_auth_header(self):
        captured = {}

        def fake_urlopen(request, timeout=None):
            captured['url'] = request.full_url
            captured['timeout'] = timeout
            captured['auth'] = request.get_header('Authorization')
            captured['payload'] = json.loads(request.data.decode('utf-8'))
            return _FakeResponse()

        with patch('mindcare.notifications.resend_backend.urlopen', fake_urlopen):
            sent = ResendEmailBackend().send_messages([self.message(cc=['cc@example.invalid'])])
        self.assertEqual(sent, 1)
        self.assertEqual(captured['url'], 'https://api.resend.com/emails')
        self.assertEqual(captured['auth'], 'Bearer re_test_dummy')
        self.assertEqual(captured['payload'], {
            'from': 'MindCare <no-reply@example.invalid>', 'to': ['to@example.invalid'],
            'subject': 'Subject', 'text': 'Body text', 'cc': ['cc@example.invalid'],
        })

    def test_html_alternative_included(self):
        msg = EmailMultiAlternatives('S', 'plain', 'a@example.invalid', ['b@example.invalid'])
        msg.attach_alternative('<p>hi</p>', 'text/html')
        with patch('mindcare.notifications.resend_backend.urlopen', return_value=_FakeResponse()) as urlopen:
            self.assertEqual(ResendEmailBackend().send_messages([msg]), 1)
        payload = json.loads(urlopen.call_args.args[0].data.decode('utf-8'))
        self.assertEqual(payload['html'], '<p>hi</p>')

    def test_http_error_raises_status_only(self):
        error = HTTPError('https://api.resend.com/emails', 422, 'Unprocessable', {}, io.BytesIO(b'secret body'))
        with patch('mindcare.notifications.resend_backend.urlopen', side_effect=error):
            with self.assertRaises(RuntimeError) as ctx:
                ResendEmailBackend().send_messages([self.message()])
        self.assertIn('422', str(ctx.exception))
        self.assertNotIn('secret body', str(ctx.exception))

    def test_fail_silently_swallows_http_error(self):
        error = HTTPError('https://api.resend.com/emails', 500, 'err', {}, io.BytesIO(b''))
        with patch('mindcare.notifications.resend_backend.urlopen', side_effect=error):
            self.assertEqual(ResendEmailBackend(fail_silently=True).send_messages([self.message()]), 0)

    @override_settings(RESEND_API_KEY='')
    def test_missing_key_raises(self):
        with self.assertRaises(RuntimeError):
            ResendEmailBackend().send_messages([self.message()])


class EmailAlertGateTests(SimpleTestCase):
    @override_settings(TRUSTED_CONTACT_EMAIL_ALERT_ENABLED=True, EMAIL_BACKEND=SMTP, RESEND_API_KEY='')
    def test_smtp_still_available(self):
        self.assertTrue(email_alert_delivery_available())

    @override_settings(TRUSTED_CONTACT_EMAIL_ALERT_ENABLED=True, EMAIL_BACKEND=RESEND, RESEND_API_KEY='re_x')
    def test_resend_with_key_available(self):
        self.assertTrue(email_alert_delivery_available())

    @override_settings(TRUSTED_CONTACT_EMAIL_ALERT_ENABLED=True, EMAIL_BACKEND=RESEND, RESEND_API_KEY='')
    def test_resend_without_key_unavailable(self):
        self.assertFalse(email_alert_delivery_available())

    @override_settings(TRUSTED_CONTACT_EMAIL_ALERT_ENABLED=False, EMAIL_BACKEND=RESEND, RESEND_API_KEY='re_x')
    def test_feature_flag_off_unavailable(self):
        self.assertFalse(email_alert_delivery_available())

    @override_settings(TRUSTED_CONTACT_EMAIL_ALERT_ENABLED=True,
                       EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', RESEND_API_KEY='re_x')
    def test_locmem_unavailable(self):
        self.assertFalse(email_alert_delivery_available())


from django.test import TestCase

from mindcare.models import User


@override_settings(EMAIL_BACKEND=RESEND, EMAIL_HOST='',
                   MINDCARE_PASSWORD_RESET_URL='https://example.invalid/reset-password',
                   DEFAULT_FROM_EMAIL='MindCare <no-reply@example.invalid>')
class PasswordResetGateTests(TestCase):
    def setUp(self):
        User.objects.create(email='reset@example.invalid', display_name='An', status='active',
                            role='user', timezone='UTC')

    @override_settings(RESEND_API_KEY='re_test_dummy')
    def test_resend_without_email_host_passes_gate(self):
        with patch('mindcare.api.account.send_mail', return_value=1) as send:
            response = self.client.post('/api/v1/auth/password-reset/request',
                                        {'email': 'reset@example.invalid'},
                                        content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content)
        send.assert_called_once()

    @override_settings(RESEND_API_KEY='')
    def test_resend_without_key_still_blocked(self):
        with patch('mindcare.api.account.send_mail') as send:
            response = self.client.post('/api/v1/auth/password-reset/request',
                                        {'email': 'reset@example.invalid'},
                                        content_type='application/json')
        self.assertEqual(response.status_code, 503, response.content)
        send.assert_not_called()
