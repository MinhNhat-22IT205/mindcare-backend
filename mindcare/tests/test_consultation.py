from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import patch

import jwt
from django.conf import settings
from django.db import IntegrityError, close_old_connections
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from mindcare.api.common import token_for
from mindcare.integrations.livekit import RoomServiceError
from mindcare.models import ConsultationBooking, ConsultationRoom, ConsultationSlot, ExpertProfile, Notification, User
from mindcare.services.consultation import close_due_rooms


BOOKINGS = '/api/v1/consultations/bookings'
EXPERTS = '/api/v1/consultations/experts'
AVAILABILITY = '/api/v1/consultations/availability'
Status = ConsultationBooking.Status


def account(name, role='user'):
    return User.objects.create(email=f'{name}@example.invalid', display_name=name, timezone='UTC',
                               status='active', role=role)


def expert_for(user):
    return ExpertProfile.objects.create(user=user, display_name=user.display_name,
                                        specialty='Tư vấn', is_active=True)


def post(client, user, url, payload):
    return client.post(url, payload, content_type='application/json',
                       HTTP_AUTHORIZATION=f'Bearer {token_for(user)}')


def published_slot(expert, start):
    return ConsultationSlot.objects.create(expert=expert, start_at=start, end_at=start + timedelta(minutes=30))


@override_settings(
    CONSULTATION_ENABLED=True,
    CONSULTATION_LIVEKIT_EXPLICIT_ROOMS=True,
    CONSULTATION_LIVEKIT_URL='wss://consult.example.invalid',
    CONSULTATION_LIVEKIT_API_KEY='consultation-test',
    CONSULTATION_LIVEKIT_API_SECRET='test-only-signing-material-minimum-length',
)
class ConsultationTests(TestCase):
    def setUp(self):
        self.user = account('client')
        self.expert_user = account('expert')
        self.expert = expert_for(self.expert_user)
        self.other = account('other')
        self.start = timezone.now() + timedelta(hours=2)
        published_slot(self.expert, self.start)
        published_slot(self.expert, self.start + timedelta(minutes=30))
        published_slot(self.expert, self.start + timedelta(hours=2))

    def book(self, *, user=None, expert=None, start=None, **extra):
        return post(self.client, user or self.user, BOOKINGS, {
            'expert_id': str((expert or self.expert).pk), 'mode': 'VIDEO',
            'start_at': (start or self.start).isoformat(), **extra,
        })

    def state(self, booking, user, action):
        return post(self.client, user, f'{BOOKINGS}/{booking.pk}/status', {'action': action})

    def token(self, booking, user):
        return post(self.client, user, f'{BOOKINGS}/{booking.pk}/token', {})

    def live_booking(self, **values):
        now = timezone.now()
        return ConsultationBooking.objects.create(**({
            'user': self.user, 'expert': self.expert, 'start_at': now - timedelta(minutes=5),
            'end_at': now + timedelta(minutes=25), 'status': Status.CONFIRMED, 'mode': 'VIDEO',
        } | values))

    def test_create_checks_time_status_role_and_fields(self):
        self.assertEqual(self.client.get(EXPERTS).status_code, 401)
        self.assertEqual(self.book(start=timezone.now() - timedelta(minutes=1)).status_code, 422)
        self.assertEqual(self.book(end_at=self.start.isoformat()).status_code, 422)
        self.assertEqual(self.book(user=self.expert_user).status_code, 422)
        self.assertEqual(self.book(user=account('technical', role='admin')).status_code, 403)
        self.expert.is_active = False
        self.expert.save()
        self.assertEqual(self.book().status_code, 404)
        self.expert.is_active = True
        self.expert.save()
        self.expert_user.status = 'inactive'
        self.expert_user.save()
        self.assertEqual(self.book().status_code, 404)
        result = self.client.get(EXPERTS, HTTP_AUTHORIZATION=f'Bearer {token_for(self.user)}')
        self.assertEqual(result.json()['data']['items'], [])
        self.expert_user.status = 'active'
        self.expert_user.save()
        result = self.book()
        self.assertEqual(result.status_code, 201)
        booking = ConsultationBooking.objects.get()
        self.assertEqual(booking.end_at, self.start + timedelta(minutes=30))
        self.assertEqual(booking.status, Status.REQUESTED)
        self.assertTrue(Notification.objects.filter(user=self.expert_user, notification_type='consultation_update').exists())
        with self.settings(CONSULTATION_ENABLED=False):
            self.assertEqual(self.book().status_code, 404)

    def test_overlaps_on_both_sides_and_allows_adjacent(self):
        second_expert = expert_for(account('second-expert'))
        self.assertEqual(self.book().status_code, 201)
        self.assertEqual(self.book(user=self.other, start=self.start + timedelta(minutes=10)).status_code, 409)
        self.assertEqual(self.book(expert=second_expert, start=self.start + timedelta(minutes=10)).status_code, 409)
        # An expert cannot also be a client at the same time.
        self.assertEqual(self.book(user=self.expert_user, expert=second_expert).status_code, 409)
        self.assertEqual(self.book(start=self.start + timedelta(minutes=30)).status_code, 201)
        with patch('mindcare.services.consultation.ConsultationBooking.objects.create', side_effect=IntegrityError):
            self.assertEqual(self.book(start=self.start + timedelta(hours=2)).status_code, 409)

    def test_owner_scoping_and_transitions(self):
        self.assertEqual(self.book().status_code, 201)
        booking = ConsultationBooking.objects.get()
        for user, expected in ((self.user, 1), (self.expert_user, 1), (self.other, 0)):
            result = self.client.get(BOOKINGS, HTTP_AUTHORIZATION=f'Bearer {token_for(user)}')
            self.assertEqual(len(result.json()['data']['items']), expected)
        self.assertEqual(self.state(booking, self.other, 'cancel').status_code, 404)
        self.assertEqual(self.state(booking, self.user, 'accept').status_code, 403)
        self.assertEqual(self.token(booking, self.other).status_code, 404)
        self.assertEqual(self.token(booking, self.user).status_code, 409)
        self.assertEqual(self.state(booking, self.expert_user, 'accept').status_code, 200)
        self.assertEqual(self.token(booking, self.user).status_code, 409)
        self.assertEqual(self.state(booking, self.expert_user, 'complete').status_code, 409)
        self.assertEqual(self.state(booking, self.user, 'cancel').status_code, 200)
        self.assertEqual(self.token(booking, self.user).status_code, 409)
        self.assertEqual(self.book().status_code, 201)
        pending = ConsultationBooking.objects.get(status=Status.REQUESTED)
        self.assertEqual(self.state(pending, self.expert_user, 'reject').status_code, 200)
        self.assertEqual(self.token(pending, self.user).status_code, 409)

    def test_publishing_reservation_and_closure(self):
        start = self.start + timedelta(days=1)

        def publish(user, when):
            return post(self.client, user, AVAILABILITY, {'start_at': when.isoformat()})

        def calendar(user):
            result = self.client.get(AVAILABILITY, {
                'from': (start - timedelta(minutes=1)).isoformat(),
                'to': (start + timedelta(hours=1)).isoformat(),
            }, HTTP_AUTHORIZATION=f'Bearer {token_for(user)}')
            self.assertEqual(result.status_code, 200)
            return result.json()['data']

        self.assertEqual(self.book(start=start).json()['error']['code'], 'CONSULTATION_SLOT_UNAVAILABLE')
        self.assertEqual(publish(self.user, start).status_code, 403)
        self.assertEqual(publish(self.expert_user, self.start - timedelta(days=1)).status_code, 422)
        created = publish(self.expert_user, start)
        self.assertEqual(created.status_code, 201)
        slot = created.json()['data']
        self.assertEqual(publish(self.expert_user, start + timedelta(minutes=5)).status_code, 409)
        self.assertEqual(calendar(self.user)['available'][0]['expert']['id'], str(self.expert.pk))
        self.assertFalse(calendar(self.user)['can_manage'])
        self.assertTrue(calendar(self.expert_user)['can_manage'])
        self.assertFalse(calendar(self.expert_user)['own'][0]['reserved'])

        def close(user):
            return self.client.delete(f"{AVAILABILITY}/{slot['id']}", HTTP_AUTHORIZATION=f'Bearer {token_for(user)}')

        self.assertEqual(close(self.user).status_code, 403)
        self.assertEqual(close(expert_for(self.other).user).status_code, 404)
        self.assertEqual(self.book(start=start).status_code, 201)
        self.assertEqual(calendar(self.user)['available'], [])
        self.assertTrue(calendar(self.expert_user)['own'][0]['reserved'])
        self.assertEqual(close(self.expert_user).status_code, 409)
        booking = ConsultationBooking.objects.get()
        self.assertEqual(self.state(booking, self.user, 'cancel').status_code, 200)
        self.assertEqual(calendar(self.user)['available'][0]['id'], slot['id'])
        self.assertEqual(close(self.expert_user).status_code, 204)
        self.assertEqual(calendar(self.user)['available'], [])

    @patch('mindcare.services.consultation.delete_consultation_room')
    @patch('mindcare.services.consultation.create_consultation_room')
    def test_call_tokens_scoped_to_room_and_completion_deletes_it(self, create, delete):
        booking = self.live_booking(mode='VOICE')
        responses = [self.token(booking, user) for user in (self.user, self.expert_user)]
        for response in responses:
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response['Cache-Control'], 'no-store')
        claims = [jwt.decode(response.json()['data']['token'], settings.CONSULTATION_LIVEKIT_API_SECRET,
                             algorithms=['HS256'], issuer=settings.CONSULTATION_LIVEKIT_API_KEY)
                  for response in responses]
        room = ConsultationRoom.objects.get(booking=booking)
        create.assert_called_once_with(room.provider_name)
        self.assertEqual(claims[0]['video']['room'], claims[1]['video']['room'])
        self.assertNotEqual(claims[0]['sub'], claims[1]['sub'])
        self.assertNotIn(str(self.user.pk), claims[0]['sub'])
        self.assertNotIn('roomCreate', claims[0]['video'])
        self.assertNotIn('roomConfig', claims[0])
        self.assertEqual(claims[0]['video']['canPublishSources'], ['microphone'])
        self.assertLessEqual(claims[0]['exp'] - claims[0]['nbf'], 60)
        self.assertEqual(self.state(booking, self.user, 'complete').status_code, 403)
        self.assertEqual(self.state(booking, self.expert_user, 'complete').status_code, 200)
        self.assertEqual(self.token(booking, self.user).status_code, 409)
        delete.assert_called_once_with(room.provider_name)
        self.assertFalse(ConsultationRoom.objects.exists())

    @patch('mindcare.services.consultation.delete_consultation_room')
    @patch('mindcare.services.consultation.create_consultation_room', side_effect=RoomServiceError)
    def test_worker_cleans_expiry_cancellation_and_account_deletion(self, create, delete):
        booking = self.live_booking()
        self.assertEqual(self.token(booking, self.user).status_code, 503)
        room = ConsultationRoom.objects.get(booking=booking)
        delete.side_effect = RoomServiceError
        self.assertEqual(self.state(booking, self.user, 'cancel').status_code, 200)
        self.assertTrue(ConsultationRoom.objects.filter(pk=room.pk).exists())
        self.assertEqual(self.token(booking, self.expert_user).status_code, 409)
        ConsultationRoom.objects.filter(pk=room.pk).update(last_close_attempt_at=timezone.now() - timedelta(seconds=5))
        now = timezone.now()
        expired = self.live_booking(start_at=now - timedelta(hours=1), end_at=now - timedelta(minutes=30))
        ConsultationRoom.objects.create(booking=expired, end_at=expired.end_at, provisioned=True)
        still_open = self.live_booking(user=self.other)
        ConsultationRoom.objects.create(booking=still_open, end_at=still_open.end_at, provisioned=True)
        still_open.user.delete()
        delete.side_effect = None
        self.assertEqual(close_due_rooms(), 3)
        self.assertFalse(ConsultationRoom.objects.exists())


@override_settings(CONSULTATION_ENABLED=True)
class ConcurrentConsultationTests(TransactionTestCase):
    def test_concurrent_requests_conflict_on_expert_and_on_client(self):
        requester = account('one')
        second_requester = account('two')
        expert = expert_for(account('expert-one'))
        second_expert = expert_for(account('expert-two'))

        for pairs, start in (
            ([(requester, expert), (second_requester, expert)], timezone.now() + timedelta(hours=1)),
            ([(requester, expert), (requester, second_expert)], timezone.now() + timedelta(hours=2)),
        ):
            for profile_id in {profile.pk for _, profile in pairs}:
                published_slot(ExpertProfile.objects.get(pk=profile_id), start)
            gate = Barrier(2)

            def place(pair):
                close_old_connections()
                try:
                    user, profile = pair
                    gate.wait(timeout=5)
                    return post(Client(), user, BOOKINGS, {
                        'expert_id': str(profile.pk), 'start_at': start.isoformat(), 'mode': 'VIDEO',
                    }).status_code
                finally:
                    close_old_connections()

            with ThreadPoolExecutor(max_workers=2) as pool:
                results = sorted(pool.map(place, pairs))
            self.assertEqual(results, [201, 409])
            self.assertEqual(ConsultationBooking.objects.filter(start_at=start).count(), 1)
