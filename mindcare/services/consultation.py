import logging
from datetime import timedelta

from django.conf import settings
from django.db import OperationalError, connection, transaction
from django.db.models import Exists, F, OuterRef, Q
from django.utils import timezone

from mindcare.api.common import fail
from mindcare.integrations.livekit import (
    RoomServiceError, create_consultation_room, delete_consultation_room, participant_token,
)
from mindcare.models import ConsultationBooking, ConsultationRoom, ConsultationSlot, ExpertProfile, Notification, User


Status = ConsultationBooking.Status
OPEN = (Status.REQUESTED, Status.CONFIRMED)
DURATION = timedelta(minutes=30)
logger = logging.getLogger(__name__)


def lock_users(user_ids):
    users = User.objects.filter(pk__in=user_ids)
    if connection.vendor == 'sqlite':
        # SQLite ignores SELECT FOR UPDATE. Acquire the database write lock before any reads.
        users.update(status=F('status'))
    return {user.pk: user for user in users.order_by('pk').select_for_update()}


def active_account(user):
    return user is not None and user.role == 'user' and user.status == 'active'


def active_participants(booking):
    return booking.expert.is_active and active_account(booking.user) and active_account(booking.expert.user)


def slot_end(start_at):
    try:
        return start_at + DURATION
    except OverflowError:
        fail(422, 'VALIDATION_ERROR')


def overlapping_bookings(start_at, end_at):
    return ConsultationBooking.objects.filter(status__in=OPEN, start_at__lt=end_at, end_at__gt=start_at)


def availability(user_id, start_at, end_at):
    now = timezone.now()
    expert = ExpertProfile.objects.filter(user_id=user_id, is_active=True).first()
    conflicts = overlapping_bookings(OuterRef('start_at'), OuterRef('end_at'))
    expert_conflicts = conflicts.filter(
        Q(user_id=OuterRef('expert__user_id')) | Q(expert__user_id=OuterRef('expert__user_id')),
    )
    slots = ConsultationSlot.objects.filter(start_at__gte=start_at, start_at__lt=end_at)
    slots = slots.select_related('expert').order_by('start_at', 'expert__display_name', 'id')
    available = slots.filter(
        start_at__gt=now, expert__is_active=True, expert__user__status='active', expert__user__role='user',
    ).exclude(expert__user_id=user_id).filter(~Exists(expert_conflicts))
    own = slots.filter(expert=expert, end_at__gt=now).annotate(reserved=Exists(expert_conflicts)) if expert else slots.none()
    return expert is not None, available, own


def require_expert(user_id):
    users = lock_users([user_id])
    expert = ExpertProfile.objects.select_for_update().filter(user_id=user_id, is_active=True).first()
    if expert is None or not active_account(users.get(user_id)):
        fail(403, 'CONSULTATION_EXPERT_REQUIRED')
    return expert


@transaction.atomic
def publish_slot(user_id, start_at):
    expert = require_expert(user_id)
    if start_at <= timezone.now():
        fail(422, 'CONSULTATION_START_IN_PAST')
    end_at = slot_end(start_at)
    if ConsultationSlot.objects.filter(expert=expert, start_at__lt=end_at, end_at__gt=start_at).exists():
        fail(409, 'CONSULTATION_SLOT_OVERLAP')
    if overlapping_bookings(start_at, end_at).filter(Q(user_id=user_id) | Q(expert=expert)).exists():
        fail(409, 'CONSULTATION_CONFLICT')
    return ConsultationSlot.objects.create(expert=expert, start_at=start_at, end_at=end_at)


@transaction.atomic
def remove_slot(user_id, slot_id):
    expert = require_expert(user_id)
    slot = ConsultationSlot.objects.filter(pk=slot_id, expert=expert).first()
    if slot is None:
        fail(404, 'NOT_FOUND')
    if overlapping_bookings(slot.start_at, slot.end_at).filter(expert=expert).exists():
        fail(409, 'CONSULTATION_SLOT_RESERVED')
    slot.delete()


def new_booking(user_id, expert_id, start_at, mode):
    # Resolve the immutable profile-to-account link before opening the SQLite write transaction.
    expert_user_id = ExpertProfile.objects.filter(pk=expert_id).values_list('user_id', flat=True).first()
    if expert_user_id is None:
        fail(404, 'EXPERT_UNAVAILABLE')
    if expert_user_id == user_id:
        fail(422, 'CONSULTATION_SELF_BOOKING')
    end_at = slot_end(start_at)
    with transaction.atomic():
        participants = {user_id, expert_user_id}
        users = lock_users(participants)
        expert = ExpertProfile.objects.select_for_update().filter(
            pk=expert_id, user_id=expert_user_id, is_active=True,
        ).first()
        if expert is None or not active_account(users.get(expert_user_id)):
            fail(404, 'EXPERT_UNAVAILABLE')
        if not active_account(users.get(user_id)):
            fail(403, 'ACCOUNT_INACTIVE')
        if start_at <= timezone.now():
            fail(422, 'CONSULTATION_START_IN_PAST')
        overlapping = overlapping_bookings(start_at, end_at).filter(
            Q(user_id__in=participants) | Q(expert__user_id__in=participants),
        )
        if overlapping.exists():
            fail(409, 'CONSULTATION_CONFLICT')
        if not ConsultationSlot.objects.filter(expert=expert, start_at=start_at, end_at=end_at).exists():
            fail(409, 'CONSULTATION_SLOT_UNAVAILABLE')
        booking = ConsultationBooking.objects.create(
            user=users[user_id], expert=expert, start_at=start_at, end_at=end_at, mode=mode,
        )
        notify(expert_user_id)
        return booking


def notify(recipient):
    Notification.objects.create(
        user_id=recipient, notification_type='consultation_update',
        title='Có cập nhật lịch tư vấn', safe_message='Mở Kết nối chuyên gia để xem lịch của bạn.',
    )


def user_bookings(user_id):
    return ConsultationBooking.objects.filter(Q(user_id=user_id) | Q(expert__user_id=user_id))


def booking_participants(user_id, booking_id):
    booking = user_bookings(user_id).filter(pk=booking_id).values_list('user_id', 'expert__user_id').first()
    if booking is None:
        fail(404, 'NOT_FOUND')
    return booking


def locked_booking(user_id, booking_id, participant_ids):
    # Match creation's lock order to serialize booking mutations with account changes.
    lock_users(participant_ids)
    booking = (
        user_bookings(user_id).select_related('user', 'expert__user')
        .select_for_update(of=('self', 'expert')).filter(pk=booking_id).first()
    )
    if booking is None:
        fail(404, 'NOT_FOUND')
    return booking


def allowed_actions(booking, user_id, now):
    expert = booking.expert.user_id == user_id
    upcoming = now < booking.start_at
    live = booking.start_at <= now < booking.end_at
    actions = []
    if booking.status in OPEN and now < booking.end_at:
        actions.append('cancel')
    if expert and booking.status == Status.REQUESTED and upcoming:
        actions.append('reject')
        if active_participants(booking):
            actions.append('accept')
    if expert and booking.status == Status.CONFIRMED and not upcoming:
        actions.append('complete')
    if booking.status == Status.CONFIRMED and live and active_participants(booking):
        actions.append('join')
    return actions


def change_booking(user_id, booking_id, action):
    participants = booking_participants(user_id, booking_id)
    with transaction.atomic():
        booking = locked_booking(user_id, booking_id, participants)
        expert_user_id = booking.expert.user_id
        if action != 'cancel' and user_id != expert_user_id:
            fail(403, 'CONSULTATION_EXPERT_REQUIRED')
        if action not in allowed_actions(booking, user_id, timezone.now()):
            fail(409, 'CONSULTATION_INVALID_TRANSITION')
        booking.status = {
            'accept': Status.CONFIRMED, 'reject': Status.REJECTED,
            'cancel': Status.CANCELLED, 'complete': Status.COMPLETED,
        }[action]
        booking.save(update_fields=['status', 'updated_at'])
        notify(expert_user_id if user_id == booking.user_id else booking.user_id)
    if action in {'cancel', 'complete'}:
        room = ConsultationRoom.objects.filter(booking_id=booking_id).first()
        if room is not None:
            try:
                close_room(room)
            except OperationalError:
                # The state change is committed. The worker retries the cleanup.
                pass
    return booking


def require_joinable(booking, user_id):
    if 'join' not in allowed_actions(booking, user_id, timezone.now()):
        fail(409, 'CONSULTATION_NOT_JOINABLE')


def issue_booking_token(user_id, booking_id):
    participants = booking_participants(user_id, booking_id)
    with transaction.atomic():
        booking = locked_booking(user_id, booking_id, participants)
        require_joinable(booking, user_id)
        # Commit an intent before calling LiveKit so a timeout or crash cannot lose cleanup.
        ConsultationRoom.objects.get_or_create(booking=booking, defaults={'end_at': booking.end_at})
    with transaction.atomic():
        booking = locked_booking(user_id, booking_id, participants)
        require_joinable(booking, user_id)
        room = ConsultationRoom.objects.select_for_update().filter(booking=booking).first()
        if room is None:
            fail(409, 'CONSULTATION_NOT_JOINABLE')
        if not room.provisioned:
            create_consultation_room(room.provider_name)
            room.provisioned = True
            room.save(update_fields=['provisioned'])
        require_joinable(booking, user_id)
        expires_at = min(booking.end_at, timezone.now() + timedelta(seconds=60))
        token = participant_token(
            room.provider_name, user_id, booking.mode,
            api_key=settings.CONSULTATION_LIVEKIT_API_KEY,
            secret=settings.CONSULTATION_LIVEKIT_API_SECRET, expires_at=int(expires_at.timestamp()),
        )
        return {'url': settings.CONSULTATION_LIVEKIT_URL, 'token': token, 'end_at': booking.end_at}


def close_room(room):
    ConsultationRoom.objects.filter(pk=room.pk).update(last_close_attempt_at=timezone.now())
    try:
        delete_consultation_room(room.provider_name)
    except RoomServiceError:
        # Keep the durable cleanup row for bounded retries by the worker.
        logger.warning('Consultation room cleanup failed room_id=%s', room.pk)
        return False
    ConsultationRoom.objects.filter(pk=room.pk).delete()
    return True


def close_due_rooms(limit=25):
    now = timezone.now()
    rooms = ConsultationRoom.objects.filter(
        Q(last_close_attempt_at__isnull=True) | Q(last_close_attempt_at__lte=now - timedelta(seconds=2)),
    )
    if settings.CONSULTATION_ENABLED:
        rooms = rooms.exclude(
            booking__isnull=False, booking__status=Status.CONFIRMED, end_at__gt=now,
            booking__user__status='active', booking__user__role='user',
            booking__expert__is_active=True, booking__expert__user__status='active',
            booking__expert__user__role='user',
        )
    due = rooms.order_by(F('last_close_attempt_at').asc(nulls_first=True), 'end_at', 'pk')[:limit]
    return sum(close_room(room) for room in due)
