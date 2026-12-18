from uuid import uuid4

import jwt
from django.conf import settings
from django.test import TestCase, override_settings

from mindcare.api.common import token_for
from mindcare.models import User


@override_settings(
    LIVEKIT_POC_ENABLED=True,
    LIVEKIT_POC_ENVIRONMENT='staging',
    LIVEKIT_POC_ROOM_NAMESPACE=str(uuid4()),
    LIVEKIT_URL='wss://livekit.example.invalid',
    LIVEKIT_API_KEY='poc-test-key',
    LIVEKIT_API_SECRET='local-test-signing-material-with-at-least-32-bytes',
)
class CallPocTests(TestCase):
    path = '/api/v1/dev/call-poc/token'

    def setUp(self):
        self.first = self.create_account('first')
        self.second = self.create_account('second')
        self.allowlist = frozenset({str(self.first.pk), str(self.second.pk)})

    def create_account(self, label, **fields):
        return User.objects.create(
            email=f'{label}@example.invalid', display_name=label, timezone='UTC',
            **({'role': 'user', 'status': 'active'} | fields),
        )

    def issue(self, account, payload=None):
        return self.client.post(
            self.path, {'mode': 'VOICE'} if payload is None else payload,
            content_type='application/json', HTTP_AUTHORIZATION=f'Bearer {token_for(account)}',
        )

    def test_disabled_or_production_does_not_issue_token(self):
        with self.settings(LIVEKIT_POC_ACCOUNT_IDS=self.allowlist):
            with self.settings(LIVEKIT_POC_ENABLED=False):
                self.assertEqual(self.issue(self.first).status_code, 404)
            with self.settings(LIVEKIT_POC_ENVIRONMENT='production', DEBUG=True):
                self.assertEqual(self.issue(self.first).status_code, 404)

    def test_auth_allowlist_and_role_are_required(self):
        outsider = self.create_account('outsider')
        with self.settings(LIVEKIT_POC_ACCOUNT_IDS=self.allowlist):
            self.assertEqual(self.client.post(self.path).status_code, 401)
            self.assertEqual(self.issue(outsider).status_code, 403)
            self.first.role = 'support'
            self.first.save(update_fields=['role'])
            self.assertEqual(self.issue(self.first).status_code, 403)
            self.second.status = 'inactive'
            self.second.save(update_fields=['status'])
            denied = self.issue(self.second)
            self.assertEqual(denied.status_code, 403)
            self.assertNotIn('data', denied.json())

    def test_token_is_private_room_scoped_and_limited_by_mode(self):
        with self.settings(LIVEKIT_POC_ACCOUNT_IDS=self.allowlist, DEBUG=False):
            first = self.claims(self.issue(self.first))
            second = self.claims(self.issue(self.second))
            video = self.claims(self.issue(self.first, {'mode': 'VIDEO'}))
        self.assertEqual(first['video']['room'], second['video']['room'])
        self.assertNotEqual(first['sub'], second['sub'])
        self.assertNotIn(str(self.first.pk), first['sub'])
        self.assertNotIn(str(self.first.pk), first['video']['room'])
        self.assertNotIn('name', first)
        self.assertTrue(first['video']['roomJoin'])
        self.assertFalse(first['video']['canPublishData'])
        self.assertNotIn('roomAdmin', first['video'])
        self.assertEqual(first['roomConfig']['name'], first['video']['room'])
        self.assertEqual(first['roomConfig']['maxParticipants'], 2)
        self.assertEqual(first['exp'] - first['nbf'], 120)
        self.assertEqual(first['video']['canPublishSources'], ['microphone'])
        self.assertNotEqual(video['video']['room'], first['video']['room'])
        self.assertEqual(video['video']['canPublishSources'], ['microphone', 'camera'])

    def test_rejects_unknown_fields_and_misconfiguration(self):
        with self.settings(LIVEKIT_POC_ACCOUNT_IDS=self.allowlist):
            for payload in ({}, {'mode': []}, {'mode': 'AUDIO'}, {'mode': 'VOICE', 'room': 'custom'}):
                with self.subTest(payload=payload):
                    self.assertEqual(self.issue(self.first, payload).status_code, 422)
            with self.settings(LIVEKIT_URL='ws://livekit.example.invalid'):
                self.assertEqual(self.issue(self.first).status_code, 503)
            with self.settings(LIVEKIT_POC_ACCOUNT_IDS=self.allowlist | {str(uuid4())}):
                self.assertEqual(self.issue(self.first).status_code, 503)

    def claims(self, response):
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Cache-Control'], 'no-store')
        data = response.json()['data']
        self.assertEqual(set(data), {'url', 'token'})
        return jwt.decode(data['token'], settings.LIVEKIT_API_SECRET, algorithms=['HS256'],
                          issuer=settings.LIVEKIT_API_KEY)
